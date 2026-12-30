"""
文件级轮次快照与回滚管理器。
在写/改/删/移/复制工具执行前捕获目标文件快照，支撑 `/diff` 预览与 `/undo` 一键回滚。
"""

import difflib
import hashlib
import os
import shutil
import stat
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ..codebase.encoding import decode_preview
from ..security import (
    is_reparse_or_symlink,
    remove_reparse_or_file,
    validate_path_ancestors_under_root,
)

MAX_SNAPSHOT_FILE_BYTES = 2 * 1024 * 1024   # 单文件快照上限 2 MB
MAX_DIR_SNAPSHOT_FILES = 50                 # 目录删除快照最多保存 50 个文件
MAX_DIR_SNAPSHOT_BYTES = 5 * 1024 * 1024    # 目录删除快照总上限 5 MB
MUTATING_TOOLS = frozenset({
    "write_file", "edit_file", "delete_file", "move_file", "copy_file", "create_directory",
})

# 目录清单只存路径和指纹，不受原始内容的内存快照上限影响。空清单表示不存在，None 表示无法核对。
DiskState = Optional[dict[Path, str]]


@dataclass
class FileSnapshot:
    """单个文件或目录在变更前的快照记录。"""

    path: Path
    existed: bool
    is_dir: bool = False
    content: Optional[bytes] = None
    skipped_reason: str = ""


@dataclass
class TurnCheckpoint:
    """单轮用户请求产生的文件变更检查点。"""

    label: str = ""
    timestamp: str = ""
    snapshots: dict[Path, FileSnapshot] = field(default_factory=dict)
    mutated_paths: list[Path] = field(default_factory=list)
    # 若删除了目录，保存目录内文件快照以供恢复
    dir_files: dict[Path, list[FileSnapshot]] = field(default_factory=dict)
    # 工具成功修改后的磁盘状态，供 /undo 识别外部后续改动
    after_states: dict[Path, DiskState] = field(default_factory=dict)
    # 记录目录移动的 (src, actual_dst)，便于超限大目录无损反向移回
    move_pairs: list[tuple[Path, Path]] = field(default_factory=list)
    pending_moves: set[tuple[Path, Path]] = field(default_factory=set)
    recreated_move_sources: set[Path] = field(default_factory=set)
    # 记录 delete_file 移入隔离回收区的 (原始路径 -> 回收区路径)，突破内存快照上限实现无损 /undo
    quarantined_deletes: dict[Path, Path] = field(default_factory=dict)
    # 被覆盖的大文件，以及移动后又被删除或覆盖的目标，都需要保留原始字节。
    disk_backups: dict[Path, Path] = field(default_factory=dict)
    moved_backups: dict[Path, Path] = field(default_factory=dict)
    # 回收目录后可能重建同名目录。仅回放回收前属于原树的变更。
    moved_dir_children: dict[Path, set[Path]] = field(default_factory=dict)
    extra_trash_paths: list[Path] = field(default_factory=list)
    workspace_root: Optional[Path] = None
    # 记录已存在祖先目录的 (st_dev, st_ino)，防止叶节点仍不存在时父目录被静默替换
    parent_identities: dict[Path, dict[Path, tuple[int, int]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.timestamp:
            self.timestamp = datetime.now().strftime("%H:%M:%S")

    def moved_source(self, target: Path) -> Optional[Path]:
        """查找仍由目标持有的移动源。相同目标可能先后承载不同源文件。"""
        for src, dst in reversed(self.move_pairs):
            if src == target:
                break
            if dst == target:
                return None if src in self.moved_backups else src
        return None


def _safe_target_path(raw_path: str, working_dir: str) -> Optional[Path]:
    """解析路径并确保严格位于工作目录之内。"""
    if not raw_path or not isinstance(raw_path, str):
        return None
    try:
        base = Path(working_dir).resolve()
        path = Path(raw_path)
        if not path.is_absolute():
            path = base / path
        resolved = path.resolve()
        if base not in resolved.parents and resolved != base:
            return None
        return resolved
    except OSError:
        return None


def _safe_link_target_path(raw_path: str, working_dir: str) -> Optional[Path]:
    """校验父目录位于工作区内，保留末级符号链接本身不解引用。"""
    if not raw_path or not isinstance(raw_path, str):
        return None
    try:
        raw = Path(raw_path)
        if raw.name in ("", ".", ".."):
            return _safe_target_path(raw_path, working_dir)
        base = Path(working_dir).resolve()
        if not raw.is_absolute():
            raw = base / raw
        parent = raw.parent.resolve()
        if parent != base and base not in parent.parents:
            return None
        entry = parent / raw.name
        if is_reparse_or_symlink(entry):
            return entry
        resolved = entry.resolve()
        if base not in resolved.parents and resolved != base:
            return None
        return resolved
    except OSError:
        return None


def _extract_target_paths(
    tool_name: str,
    args: dict[str, Any],
    working_dir: str,
    *,
    strict: bool = False,
) -> list[Path]:
    """从工具参数中提取可能被修改的工作区路径列表；strict 模式下遇越界目标直接抛 ValueError。"""
    if tool_name not in MUTATING_TOOLS or not isinstance(args, dict):
        return []
    base = Path(working_dir).resolve()
    paths: list[Path] = []
    seen: set[Path] = set()

    def _add_path(p: Optional[Path]) -> None:
        # 跳过工作目录本身与重复路径
        if p is None or p == base or p in seen:
            return
        seen.add(p)
        paths.append(p)

    def _reject(msg: str) -> None:
        if strict:
            raise ValueError(msg)

    if tool_name == "move_file":
        src = args.get("source")
        dst = args.get("destination")
        src_resolved = _safe_link_target_path(src, working_dir) if isinstance(src, str) and src else None
        dst_resolved = _safe_link_target_path(dst, working_dir) if isinstance(dst, str) and dst else None
        if isinstance(src, str) and src and src_resolved is None:
            _reject(f"Path traversal denied: {src} is outside working directory")
        if isinstance(dst, str) and dst and dst_resolved is None:
            _reject(f"Path traversal denied: {dst} is outside working directory")
        _add_path(src_resolved)
        if (
            src_resolved is not None
            and dst_resolved is not None
            and (src_resolved.exists() or is_reparse_or_symlink(src_resolved))
            and dst_resolved.exists()
            and dst_resolved.is_dir()
            and not is_reparse_or_symlink(dst_resolved)
            and dst_resolved != src_resolved
        ):
            # shutil.move(src, existing_dir) 会将源项移入 existing_dir/src.name，避免回滚误删已有目录
            expanded = dst_resolved / src_resolved.name
            err = validate_path_ancestors_under_root(expanded, base, allow_leaf_symlink=False)
            if err:
                _reject(err)
            else:
                _add_path(expanded)
        else:
            if dst_resolved is not None and strict:
                err = validate_path_ancestors_under_root(
                    dst_resolved, base, allow_leaf_symlink=False
                )
                if err:
                    _reject(err)
            _add_path(dst_resolved)
        return paths

    if tool_name == "create_directory":
        raw_dir = args.get("directory_path") or args.get("path")
        if isinstance(raw_dir, str) and raw_dir:
            target = _safe_target_path(raw_dir, working_dir)
            if target is None:
                _reject(f"Path traversal denied: {raw_dir} is outside working directory")
            elif target != base:
                err = validate_path_ancestors_under_root(target, base, allow_leaf_symlink=False)
                if err:
                    _reject(err)
                    return paths
                # 向上定位工作区内最高一层尚不存在的祖先目录，回滚时一并清理新建空链
                highest_new = target
                while highest_new.parent != base and base in highest_new.parent.parents and not highest_new.parent.exists():
                    highest_new = highest_new.parent
                if not highest_new.exists():
                    _add_path(highest_new)
        return paths

    raw_targets: list[str] = []
    if tool_name in ("write_file", "edit_file", "delete_file"):
        target = args.get("file_path") or args.get("path")
        if isinstance(target, str) and target:
            raw_targets.append(target)
    elif tool_name == "copy_file":
        src = args.get("source")
        dst = args.get("destination")
        if isinstance(src, str) and src and isinstance(dst, str) and dst:
            from .file_tools import resolve_copy_target

            resolved = resolve_copy_target(src, dst, working_dir)
            if isinstance(resolved, str):
                _reject(resolved)
                return paths
            _, actual_dst, _ = resolved
            _add_path(actual_dst)
        return paths

    for raw in raw_targets:
        resolver = _safe_link_target_path if tool_name == "delete_file" else _safe_target_path
        resolved = resolver(raw, working_dir)
        if resolved is None:
            _reject(f"Path traversal denied: {raw} is outside working directory")
            continue
        if strict:
            err = validate_path_ancestors_under_root(
                resolved, base, allow_leaf_symlink=(tool_name == "delete_file")
            )
            if err:
                _reject(err)
                continue
        _add_path(resolved)
    return paths


def _record_parent_identities(turn: TurnCheckpoint, path: Path) -> None:
    root = turn.workspace_root
    if root is None:
        return
    try:
        rel = path.parent.relative_to(root)
    except ValueError:
        return
    recorded = turn.parent_identities.setdefault(path, {})
    cur = root
    for anc in (cur, *(cur / Path(*rel.parts[: i + 1]) for i in range(len(rel.parts)))):
        if anc in recorded:
            continue
        if anc.exists() and not is_reparse_or_symlink(anc):
            try:
                st = anc.lstat()
            except OSError:
                continue
            recorded[anc] = (st.st_dev, st.st_ino)


def _validate_checkpoint_path(
    path: Path,
    root: Optional[Path],
    *,
    allow_leaf_symlink: bool = False,
) -> Optional[str]:
    if root is None:
        return None
    return validate_path_ancestors_under_root(path, root, allow_leaf_symlink=allow_leaf_symlink)


def _ensure_safe_parent_dirs(path: Path, root: Optional[Path]) -> None:
    if root is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        return
    err = validate_path_ancestors_under_root(path, root, allow_leaf_symlink=True)
    if err:
        raise OSError(err)
    resolved_root = root.resolve()
    rel = path.parent.relative_to(resolved_root)
    cur = resolved_root
    for part in rel.parts:
        cur = cur / part
        if is_reparse_or_symlink(cur):
            raise OSError(f"Path traversal denied: ancestor is a symlink or reparse point ({cur})")
        if not cur.exists():
            cur.mkdir(exist_ok=True)
        if is_reparse_or_symlink(cur):
            raise OSError(f"Path traversal denied: ancestor is a symlink or reparse point ({cur})")


def _atomic_write_bytes_under_root(path: Path, data: bytes, root: Optional[Path]) -> None:
    err = _validate_checkpoint_path(path, root, allow_leaf_symlink=False)
    if err:
        raise OSError(err)
    _ensure_safe_parent_dirs(path, root)
    err = _validate_checkpoint_path(path, root, allow_leaf_symlink=False)
    if err:
        raise OSError(err)
    tmp = path.parent / f".hydra-undo-{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        err = _validate_checkpoint_path(path, root, allow_leaf_symlink=False)
        if err:
            raise OSError(err)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_bytes_nofollow(path: Path, root: Optional[Path]) -> bytes:
    err = _validate_checkpoint_path(path, root, allow_leaf_symlink=False)
    if err:
        raise OSError(err)
    if os.name != "nt" and hasattr(os, "O_NOFOLLOW"):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            return f.read()
    if is_reparse_or_symlink(path):
        raise OSError(f"Path traversal denied: refusing to read symlink or reparse point ({path})")
    return path.read_bytes()


def _capture_disk_state(path: Path) -> DiskState:
    """记录每个目录项的状态，不跟随链接，读取出错时禁止无确认回滚。"""
    state: dict[Path, str] = {}

    def visit(item: Path, mode: int) -> None:
        if stat.S_ISLNK(mode) or is_reparse_or_symlink(item):
            try:
                target = os.readlink(item)
            except OSError:
                target = "<reparse>"
            state[item] = f"link:{target}"
        elif stat.S_ISDIR(mode):
            state[item] = "dir"
            for child in item.iterdir():
                visit(child, child.lstat().st_mode)
        elif stat.S_ISREG(mode):
            digest = hashlib.sha256()
            with item.open("rb") as stream:
                for chunk in iter(lambda: stream.read(256 * 1024), b""):
                    digest.update(chunk)
            state[item] = digest.hexdigest()
        else:
            raise OSError(f"无法核对特殊文件 {item}")

    try:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return {}
        visit(path, mode)
        return state
    except (OSError, RecursionError):
        return None


def _merge_disk_state(states: dict[Path, DiskState], path: Path, state: DiskState) -> None:
    """按变更顺序覆盖目标子树，不重采样同目录下的外部改动。"""
    for ancestor in path.parents:
        if ancestor not in states:
            continue
        previous = states[ancestor]
        if previous is None or state is None:
            states[ancestor] = None
            return
        # 多轮合并时保持原检查点不变，取消回滚后仍能逐轮重试。
        merged = {p: v for p, v in previous.items() if not p.is_relative_to(path)}
        if state:
            for parent in path.parents:
                merged[parent] = "dir"
                if parent == ancestor:
                    break
            merged.update(state)
        states[ancestor] = merged
        return
    for child in list(states):
        if child.is_relative_to(path):
            del states[child]
    states[path] = state


def _snapshot_single_file(path: Path) -> FileSnapshot:
    """捕获单个文件的原始字节快照。"""
    if is_reparse_or_symlink(path):
        return FileSnapshot(
            path=path,
            existed=True,
            skipped_reason="符号链接由隔离回收区或移动配对保留",
        )
    if not path.exists():
        return FileSnapshot(path=path, existed=False)
    if path.is_dir():
        return FileSnapshot(path=path, existed=True, is_dir=True)
    try:
        size = path.stat().st_size
        if size > MAX_SNAPSHOT_FILE_BYTES:
            return FileSnapshot(
                path=path,
                existed=True,
                skipped_reason=f"文件超过 {MAX_SNAPSHOT_FILE_BYTES // (1024 * 1024)}MB，未快照",
            )
        return FileSnapshot(path=path, existed=True, content=path.read_bytes())
    except OSError as exc:
        return FileSnapshot(path=path, existed=True, skipped_reason=f"读取失败: {exc}")


def _snapshot_directory(dir_path: Path) -> list[FileSnapshot]:
    """递归捕获待删除或待移动目录内的文件与空子目录快照（受文件数与总字节数双重限制）。"""
    captured: list[FileSnapshot] = []
    file_count = 0
    total_bytes = 0
    def onerror(exc: OSError) -> None:
        raise exc

    for root, dirs, files in os.walk(dir_path, onerror=onerror):
        root_path = Path(root)
        if any(is_reparse_or_symlink(root_path / name) for name in dirs):
            captured.append(FileSnapshot(root_path, True, skipped_reason="需要完整保留目录链接"))
            return captured
        if root_path != dir_path and not dirs and not files:
            captured.append(FileSnapshot(path=root_path, existed=True, is_dir=True))
            continue
        for name in files:
            file_path = root_path / name
            if is_reparse_or_symlink(file_path):
                captured.append(FileSnapshot(file_path, True, skipped_reason="需要完整保留文件链接"))
                return captured
            if file_count >= MAX_DIR_SNAPSHOT_FILES:
                captured.append(FileSnapshot(
                    path=file_path,
                    existed=True,
                    skipped_reason=f"目录文件超过 {MAX_DIR_SNAPSHOT_FILES} 个上限，未完整快照",
                ))
                return captured
            snap = _snapshot_single_file(file_path)
            if snap.content is not None:
                if total_bytes + len(snap.content) > MAX_DIR_SNAPSHOT_BYTES:
                    captured.append(FileSnapshot(
                        path=file_path,
                        existed=True,
                        skipped_reason=f"目录快照超过 {MAX_DIR_SNAPSHOT_BYTES // (1024 * 1024)}MB 上限",
                    ))
                    return captured
                total_bytes += len(snap.content)
            captured.append(snap)
            file_count += 1
    return captured


class CheckpointManager:
    """按对话轮次管理文件快照，支持并发安全的捕获、Diff 预览与逆序回滚。"""

    def __init__(self, max_checkpoints: int = 20):
        self.max_checkpoints = max(1, max_checkpoints)
        self._lock = threading.Lock()
        self._current_turn: Optional[TurnCheckpoint] = None
        self._history: list[TurnCheckpoint] = []
        self._trash_dir: Optional[Path] = None

    def _ensure_trash_dir_locked(self) -> Path:
        if self._trash_dir is None or not self._trash_dir.exists():
            root = Path(tempfile.mkdtemp(prefix="hydra-trash-")).resolve()
            if os.name != "nt":
                try:
                    os.chmod(root, 0o700)
                except OSError:
                    pass
            self._trash_dir = root
        return self._trash_dir

    @staticmethod
    def _remove_path_quiet(path: Path) -> None:
        try:
            if is_reparse_or_symlink(path) or path.is_file():
                remove_reparse_or_file(path)
            elif path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass

    def _cleanup_turn_trash(self, turn: TurnCheckpoint) -> None:
        paths = list(turn.extra_trash_paths)
        turn.extra_trash_paths.clear()
        for backups in (turn.quarantined_deletes, turn.disk_backups, turn.moved_backups):
            paths.extend(backups.values())
            backups.clear()
        for p in paths:
            self._remove_path_quiet(p)

    def cleanup_trash(self) -> None:
        """清理当前会话隔离回收区中的全部临时备份文件。"""
        with self._lock:
            turns = list(self._history)
            if self._current_turn is not None and self._current_turn not in turns:
                turns.append(self._current_turn)
            trash_dir = self._trash_dir
            self._trash_dir = None
        for turn in turns:
            self._cleanup_turn_trash(turn)
        if trash_dir is not None and trash_dir.exists():
            shutil.rmtree(trash_dir, ignore_errors=True)

    def quarantine_path(self, target: Path) -> Optional[Path]:
        """将待删除路径移入会话隔离回收区，使超限大文件与大目录也可通过 /undo 无损恢复。"""
        try:
            resolved = (target.parent.resolve() / target.name) if is_reparse_or_symlink(target) else target.resolve()
        except OSError:
            return None
        if not resolved.exists() and not is_reparse_or_symlink(resolved):
            return None
        with self._lock:
            trash_root = self._ensure_trash_dir_locked()
            if self._current_turn is None:
                self._current_turn = TurnCheckpoint(label="delete_file")
            turn = self._current_turn
            safe_name = resolved.name or "item"
            dest = trash_root / f"{uuid.uuid4().hex[:10]}_{safe_name}"
        try:
            shutil.move(str(resolved), str(dest))
        except OSError:
            return None
        with self._lock:
            snap = turn.snapshots.get(resolved)
            existed_before = True if snap is None else snap.existed
            moved_src = turn.moved_source(resolved)
            if moved_src is not None:
                # 移入后删除的目标在轮次开始时可能不存在，但它承载了移动源的唯一副本。
                turn.moved_backups[moved_src] = dest
                if dest.is_dir() and not is_reparse_or_symlink(dest):
                    turn.moved_dir_children[moved_src] = {
                        p for p in turn.mutated_paths if resolved in p.parents
                    }
            elif existed_before and resolved not in turn.quarantined_deletes:
                turn.quarantined_deletes[resolved] = dest
            else:
                turn.extra_trash_paths.append(dest)
        return dest

    def begin_turn(self, label: str = "") -> None:
        """开启新的待记录轮次（仅在发生真实成功修改后才会进入历史栈）。"""
        with self._lock:
            if self._current_turn is not None and not self._current_turn.mutated_paths:
                self._cleanup_turn_trash(self._current_turn)
            self._current_turn = TurnCheckpoint(label=(label or "").strip())

    def _backup_file_locked(self, path: Path) -> Path:
        """大文件覆盖前复制到会话临时目录。复制失败时交由调用方中止提交。"""
        backup = self._ensure_trash_dir_locked() / uuid.uuid4().hex
        try:
            shutil.copy2(path, backup)
        except OSError:
            self._remove_path_quiet(backup)
            raise
        return backup

    @staticmethod
    def _restore_backup(backup: Path, path: Path, *, root: Optional[Path] = None) -> None:
        """用同目录临时文件原子恢复，跨盘复制失败时保留原路径和备份。"""
        err = _validate_checkpoint_path(path, root, allow_leaf_symlink=False)
        if err:
            raise OSError(err)
        _ensure_safe_parent_dirs(path, root)
        tmp = path.parent / f".hydra-undo-{uuid.uuid4().hex}.tmp"
        try:
            shutil.copy2(backup, tmp)
            err = _validate_checkpoint_path(path, root, allow_leaf_symlink=False)
            if err:
                raise OSError(err)
            if path.exists() and path.is_dir() and not is_reparse_or_symlink(path):
                shutil.rmtree(path)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    def capture_before(self, tool_name: str, args: dict[str, Any], working_dir: str) -> list[Path]:
        """在变更工具执行前，为当前轮次内首次触及的目标路径保存快照。"""
        paths = _extract_target_paths(tool_name, args, working_dir, strict=True)
        if not paths:
            return []
        root = Path(working_dir).resolve()
        with self._lock:
            if self._current_turn is None:
                self._current_turn = TurnCheckpoint(label=tool_name, workspace_root=root)
            elif self._current_turn.workspace_root is None:
                self._current_turn.workspace_root = root
            elif self._current_turn.workspace_root != root:
                raise ValueError("Path traversal denied: checkpoint workspace root mismatch")
            turn = self._current_turn
            turn.pending_moves = {
                pair for pair in turn.pending_moves if not any(p in paths for p in pair)
            }
            for path in paths:
                _record_parent_identities(turn, path)
                is_overwrite = (
                    tool_name in ("write_file", "edit_file", "copy_file")
                    or (tool_name == "move_file" and len(paths) == 2 and path == paths[1])
                )
                if path not in turn.mutated_paths:
                    # 失败或取消的工具不应决定下一次成功写入的回滚版本。
                    stale = turn.disk_backups.pop(path, None)
                    if stale is not None:
                        self._remove_path_quiet(stale)
                    turn.dir_files.pop(path, None)
                    snap = _snapshot_single_file(path)
                    turn.snapshots[path] = snap
                    if is_overwrite and snap.skipped_reason:
                        turn.disk_backups[path] = self._backup_file_locked(path)
                    if tool_name in ("delete_file", "move_file") and snap.existed and snap.is_dir:
                        turn.dir_files[path] = _snapshot_directory(path)
                elif is_overwrite and path.is_file():
                    moved_src = turn.moved_source(path)
                    if moved_src is not None:
                        turn.moved_backups[moved_src] = self._backup_file_locked(path)
            if tool_name == "move_file" and len(paths) == 2:
                src_p, dst_p = paths[0], paths[1]
                src_snap = turn.snapshots[src_p]
                is_chained = turn.moved_source(src_p) is not None
                incomplete = src_snap.skipped_reason or any(
                    child.skipped_reason for child in turn.dir_files.get(src_p, [])
                )
                if is_chained or (incomplete and src_p not in turn.disk_backups):
                    turn.pending_moves.add((src_p, dst_p))
        return paths

    def mark_mutated(self, paths: list[Path]) -> None:
        """工具执行成功后将受影响路径登记到当前轮次，并确保检查点已入栈。"""
        if not paths:
            return
        with self._lock:
            if self._current_turn is None:
                return
            turn = self._current_turn
            if len(paths) == 2 and (paths[0], paths[1]) in turn.pending_moves:
                pair = (paths[0], paths[1])
                turn.pending_moves.remove(pair)
                turn.move_pairs.append(pair)
            for path in paths:
                if path not in turn.mutated_paths:
                    turn.mutated_paths.append(path)
                _record_parent_identities(turn, path)
                _merge_disk_state(turn.after_states, path, _capture_disk_state(path))
            for src_p, _ in turn.move_pairs:
                if any(p == src_p or src_p in p.parents for p in paths):
                    if src_p.exists() or is_reparse_or_symlink(src_p):
                        turn.recreated_move_sources.add(src_p)
                    else:
                        turn.recreated_move_sources.discard(src_p)
            if not self._history or self._history[-1] is not turn:
                self._history.append(turn)
                if len(self._history) > self.max_checkpoints:
                    evicted = self._history[: len(self._history) - self.max_checkpoints]
                    self._history = self._history[-self.max_checkpoints:]
                    for old_turn in evicted:
                        self._cleanup_turn_trash(old_turn)

    @property
    def checkpoint_count(self) -> int:
        with self._lock:
            return len(self._history)

    def clear(self) -> None:
        self.cleanup_trash()
        with self._lock:
            self._current_turn = None
            self._history.clear()

    def get_latest_diff(self, working_dir: str) -> list[tuple[str, str, list[str]]]:
        """对比最近一次检查点与磁盘现状，返回 (相对路径, 状态, unified_diff 行)。"""
        base = Path(working_dir).resolve()
        with self._lock:
            if not self._history:
                return []
            turn = self._history[-1]
            items = [(p, turn.snapshots[p]) for p in turn.mutated_paths if p in turn.snapshots]

        results: list[tuple[str, str, list[str]]] = []
        diff_root = turn.workspace_root or base
        for path, snap in items:
            try:
                rel = str(path.relative_to(diff_root))
            except ValueError:
                rel = str(path)

            boundary_err = _validate_checkpoint_path(path, diff_root, allow_leaf_symlink=False)
            if boundary_err:
                results.append((rel, "skipped", [f"（已跳过：{boundary_err}）"]))
                continue

            if snap.skipped_reason:
                if path in turn.disk_backups:
                    status = "modified" if path.exists() else "deleted"
                    results.append((rel, status, ["（已保留磁盘备份，支持 /undo 无损恢复）"]))
                elif path in turn.quarantined_deletes and turn.quarantined_deletes[path].exists():
                    results.append((rel, "deleted", ["（已移入隔离回收区，支持 /undo 无损恢复）"]))
                else:
                    results.append((rel, "skipped", [f"（{snap.skipped_reason}）"]))
                continue

            if snap.is_dir:
                exists_now = path.exists()
                status = "deleted" if (snap.existed and not exists_now) else "modified"
                results.append((rel, status, [f"（目录变更：{status}）"]))
                continue

            exists_now = path.exists() and path.is_file()
            if not snap.existed and exists_now:
                status = "created"
                before_text = ""
                try:
                    after_text = decode_preview(_read_bytes_nofollow(path, diff_root))
                except OSError:
                    results.append((rel, status, ["（无法读取新建文件）"]))
                    continue
            elif snap.existed and not exists_now:
                status = "deleted"
                before_text = decode_preview(snap.content or b"")
                after_text = ""
            elif snap.existed and exists_now:
                before_bytes = snap.content or b""
                try:
                    after_bytes = _read_bytes_nofollow(path, diff_root)
                except OSError:
                    results.append((rel, "modified", ["（无法读取当前文件）"]))
                    continue
                if before_bytes == after_bytes:
                    continue
                status = "modified"
                before_text = decode_preview(before_bytes)
                after_text = decode_preview(after_bytes)
            else:
                continue

            if "\x00" in before_text[:8192] or "\x00" in after_text[:8192]:
                results.append((rel, status, ["（二进制文件已变更）"]))
                continue
            diff_lines = list(difflib.unified_diff(
                before_text.splitlines(),
                after_text.splitlines(),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                n=3,
                lineterm="",
            ))
            results.append((rel, status, diff_lines))
        return results

    def _restore_single_path(
        self,
        turn: TurnCheckpoint,
        recorded: Path,
        logs: list[str],
        done_paths: list[Path],
        failed_paths: list[Path],
        *,
        restore_to: Optional[Path] = None,
        restore_root: Optional[Path] = None,
    ) -> bool:
        """恢复单个已记录路径，返回是否成功。"""
        # 快照和重试仍按原路径索引，移动后又被删除的子项在回收区内恢复。
        path = restore_to if restore_to is not None else recorded
        effective_root = restore_root if restore_root is not None else (
            turn.workspace_root if restore_to is None else self._trash_dir
        )
        snap = turn.snapshots.get(recorded)
        if snap is None:
            done_paths.append(recorded)
            return True
        if recorded in turn.disk_backups:
            try:
                self._restore_backup(turn.disk_backups[recorded], path, root=effective_root)
                logs.append(f"  ✓ 已从磁盘备份恢复 {path}")
                done_paths.append(recorded)
                return True
            except OSError as exc:
                logs.append(f"  ✗ 恢复备份失败 {path}: {exc}")
                failed_paths.append(recorded)
                return False
        snap_incomplete = (
            bool(snap.skipped_reason)
            or (snap.existed and not snap.is_dir and snap.content is None)
            or (
                snap.existed
                and snap.is_dir
                and any(child.skipped_reason for child in turn.dir_files.get(recorded, []))
            )
        )
        quarantined = turn.quarantined_deletes.get(recorded)
        if snap_incomplete and quarantined is not None and (quarantined.exists() or is_reparse_or_symlink(quarantined)):
            try:
                err = _validate_checkpoint_path(path, effective_root, allow_leaf_symlink=True)
                if err:
                    raise OSError(err)
                if path.exists() or is_reparse_or_symlink(path):
                    self._remove_path_quiet(path)
                _ensure_safe_parent_dirs(path, effective_root)
                shutil.move(str(quarantined), str(path))
                turn.quarantined_deletes.pop(recorded, None)
                logs.append(f"  ✓ 已从隔离回收区无损恢复 {path}")
                done_paths.append(recorded)
                return True
            except OSError as exc:
                logs.append(f"  ✗ 从隔离回收区恢复失败 {path}: {exc}")
                failed_paths.append(recorded)
                return False
        if snap_incomplete:
            reason = snap.skipped_reason or "目录快照不完整且回收区备份不可用"
            logs.append(f"  ! 跳过 {path}: {reason}")
            failed_paths.append(recorded)
            return False
        try:
            err = _validate_checkpoint_path(path, effective_root, allow_leaf_symlink=(not snap.existed))
            if err:
                raise OSError(err)
            if snap.is_dir:
                dir_snaps = turn.dir_files.get(recorded, [])
                if snap.existed:
                    # 重试时目录可能已由上次部分恢复创建，必须继续逐项写回快照内容
                    if (path.exists() or is_reparse_or_symlink(path)) and (
                        is_reparse_or_symlink(path) or not path.is_dir()
                    ):
                        remove_reparse_or_file(path)
                    _ensure_safe_parent_dirs(path, effective_root)
                    path.mkdir(parents=True, exist_ok=True)
                    restored = 0
                    for child in dir_snaps:
                        child_path = path / child.path.relative_to(recorded)
                        child_err = _validate_checkpoint_path(
                            child_path, effective_root, allow_leaf_symlink=False
                        )
                        if child_err:
                            raise OSError(child_err)
                        if child.is_dir:
                            if (child_path.exists() or is_reparse_or_symlink(child_path)) and (
                                is_reparse_or_symlink(child_path) or not child_path.is_dir()
                            ):
                                remove_reparse_or_file(child_path)
                            _ensure_safe_parent_dirs(child_path, effective_root)
                            child_path.mkdir(parents=True, exist_ok=True)
                            continue
                        if child.content is not None:
                            if child_path.exists() and child_path.is_dir() and not is_reparse_or_symlink(child_path):
                                shutil.rmtree(child_path)
                            _atomic_write_bytes_under_root(child_path, child.content, effective_root)
                            restored += 1
                    logs.append(f"  ✓ 已恢复目录 {path}（{restored} 个文件）")
                elif path.exists() or is_reparse_or_symlink(path):
                    if is_reparse_or_symlink(path):
                        remove_reparse_or_file(path)
                    else:
                        shutil.rmtree(path)
                    logs.append(f"  ✓ 已移除新建目录 {path}")
                done_paths.append(recorded)
                return True

            if not snap.existed:
                if path.exists() or is_reparse_or_symlink(path):
                    if is_reparse_or_symlink(path) or path.is_file():
                        remove_reparse_or_file(path)
                    elif path.is_dir():
                        shutil.rmtree(path)
                    logs.append(f"  ✓ 已移除新建文件 {path}")
            elif snap.content is not None:
                if path.exists() and path.is_dir() and not is_reparse_or_symlink(path):
                    shutil.rmtree(path)
                _atomic_write_bytes_under_root(path, snap.content, effective_root)
                logs.append(f"  ✓ 已恢复 {path}")
            done_paths.append(recorded)
            return True
        except OSError as exc:
            logs.append(f"  ✗ 恢复失败 {path}: {exc}")
            failed_paths.append(recorded)
            return False

    def undo(self, steps: int = 1, *, force: bool = False) -> tuple[bool, list[str]]:
        """弹出最近 `steps` 个检查点并按逆序恢复磁盘文件状态。"""
        if steps <= 0:
            return False, ["回滚步数必须为正整数。"]

        with self._lock:
            if not self._history:
                return False, ["当前没有可回滚的文件变更记录。"]
            actual_steps = min(steps, len(self._history))
            batch = self._history[-actual_steps:]
            boundary_violations: list[str] = []
            seen_violation_paths: set[Path] = set()
            for turn in batch:
                turn_paths = list(turn.mutated_paths) + list(turn.after_states.keys())
                for src_p, dst_p in turn.move_pairs:
                    turn_paths.extend((src_p, dst_p))
                for p in turn_paths:
                    if p in seen_violation_paths:
                        continue
                    err = _validate_checkpoint_path(p, turn.workspace_root, allow_leaf_symlink=True)
                    if err:
                        seen_violation_paths.add(p)
                        boundary_violations.append(f"  ! {p}: {err}")
            if boundary_violations:
                logs = ["检测到检查点路径的父目录已变更或越出工作区边界，已拒绝回滚："]
                logs.extend(boundary_violations)
                return False, logs

            if not force:
                expected_states: dict[Path, DiskState] = {}
                mutated_in_batch: set[Path] = set()
                for turn in batch:
                    mutated_in_batch.update(turn.mutated_paths)
                    for path, state in turn.after_states.items():
                        _merge_disk_state(expected_states, path, state)
                conflicts = [
                    path for path, expected in expected_states.items()
                    if expected is None or _capture_disk_state(path) != expected
                ]
                conflict_set = set(conflicts)
                for turn in batch:
                    for path, anc_map in turn.parent_identities.items():
                        if path in conflict_set:
                            continue
                        for anc, expected_id in anc_map.items():
                            if anc in mutated_in_batch or any(m in anc.parents for m in mutated_in_batch):
                                continue
                            try:
                                if is_reparse_or_symlink(anc) or not anc.exists():
                                    conflicts.append(path)
                                    conflict_set.add(path)
                                    break
                                st = anc.lstat()
                                if (st.st_dev, st.st_ino) != expected_id:
                                    conflicts.append(path)
                                    conflict_set.add(path)
                                    break
                            except OSError:
                                conflicts.append(path)
                                conflict_set.add(path)
                                break
                if conflicts:
                    logs = ["以下文件在变更后已被外部修改或无法核对，已取消回滚："]
                    for p in conflicts:
                        logs.append(f"  ! {p}")
                    logs.append("如需强制覆盖，请使用 /undo --force（或 /undo <步数> --force）。")
                    return False, logs
            targets = list(reversed(batch))

        logs: list[str] = []
        all_ok = True
        for turn in targets:
            label_info = f"（{turn.label}）" if turn.label else ""
            logs.append(f"回滚检查点 [{turn.timestamp}]{label_info}:")
            done_paths: list[Path] = []
            failed_paths: list[Path] = []
            # 快照不完整的移动（含大单文件、大目录及链式移动）必须反向移回，避免先删目标导致唯一副本丢失
            handled_by_move: set[Path] = set()
            lossless_pairs = turn.move_pairs
            earlier_dsts_by_idx: list[set[Path]] = []
            seen_dsts: set[Path] = set()
            for _, dst_p in lossless_pairs:
                earlier_dsts_by_idx.append(set(seen_dsts))
                seen_dsts.add(dst_p)

            failed_set: set[Path] = set()
            mutated_index = {p: i for i, p in enumerate(turn.mutated_paths)}
            # 父目录仍在回收区时，嵌套移动的源和目标都可能位于备份树内。
            # 从外到内登记位置，让子目录自己的备份优先。
            relocated: dict[Path, Path] = {}
            for source, destination in lossless_pairs:
                for child in turn.moved_dir_children.get(source, ()):
                    if destination in child.parents:
                        relocated[child] = turn.moved_backups[source] / child.relative_to(destination)
            for idx in range(len(lossless_pairs) - 1, -1, -1):
                src_p, dst_p = lossless_pairs[idx]
                if src_p not in turn.mutated_paths or dst_p not in turn.mutated_paths:
                    continue
                if dst_p in failed_set or src_p in failed_set or any(dst_p in p.parents for p in failed_set):
                    failed_paths.extend([dst_p, src_p])
                    failed_set.update([dst_p, src_p])
                    handled_by_move.update([dst_p, src_p])
                    # 子项尚未移回时不得移走父目录，也不能在工作区重建其余子项。
                    handled_by_move.update(p for p in turn.mutated_paths if dst_p in p.parents)
                    all_ok = False
                    continue
                try:
                    src_location = relocated.get(src_p, src_p)
                    dst_location = relocated.get(dst_p, dst_p)
                    src_root = self._trash_dir if src_p in relocated else turn.workspace_root
                    dst_root = self._trash_dir if dst_p in relocated else turn.workspace_root
                    src_err = _validate_checkpoint_path(src_location, src_root, allow_leaf_symlink=True)
                    if src_err:
                        raise OSError(src_err)
                    restore_from = turn.moved_backups.get(src_p, dst_location)
                    if restore_from == dst_location:
                        dst_err = _validate_checkpoint_path(dst_location, dst_root, allow_leaf_symlink=True)
                        if dst_err:
                            raise OSError(dst_err)
                    src_exists = src_location.exists() or is_reparse_or_symlink(src_location)
                    can_replace_src = (not src_exists) or (src_p in turn.recreated_move_sources)
                    if (restore_from.exists() or is_reparse_or_symlink(restore_from)) and restore_from != src_location and can_replace_src:
                        # 移回大目录前先原地还原其移动后被改/新建/删除的子路径，避免产生幽灵目标目录
                        if restore_from.is_dir() and not is_reparse_or_symlink(restore_from):
                            dst_idx = mutated_index[dst_p]
                            saved_children = turn.moved_dir_children.get(src_p)
                            dst_children = [
                                child_p
                                for child_p in reversed(turn.mutated_paths)
                                if (
                                    dst_p in child_p.parents
                                    and mutated_index[child_p] > dst_idx
                                    and child_p not in handled_by_move
                                    and (saved_children is None or child_p in saved_children)
                                )
                            ]
                            child_failed = False
                            child_root = dst_root if restore_from == dst_location else self._trash_dir
                            for child_p in dst_children:
                                ok_child = self._restore_single_path(
                                    turn, child_p, logs, done_paths, failed_paths,
                                    restore_to=restore_from / child_p.relative_to(dst_p),
                                    restore_root=child_root,
                                )
                                handled_by_move.add(child_p)
                                if not ok_child:
                                    child_failed = True
                                    failed_set.add(child_p)
                            if child_failed:
                                failed_paths.extend([dst_p, src_p])
                                failed_set.update([dst_p, src_p])
                                handled_by_move.update([dst_p, src_p])
                                all_ok = False
                                continue
                        _ensure_safe_parent_dirs(src_location, src_root)
                        swapped: Optional[Path] = None
                        if src_exists:
                            swapped = src_location.parent / f".hydra-undo-swap-{uuid.uuid4().hex}"
                            shutil.move(str(src_location), str(swapped))
                        try:
                            shutil.move(str(restore_from), str(src_location))
                        except OSError:
                            if (
                                swapped is not None
                                and (swapped.exists() or is_reparse_or_symlink(swapped))
                                and not src_location.exists()
                                and not is_reparse_or_symlink(src_location)
                            ):
                                try:
                                    shutil.move(str(swapped), str(src_location))
                                except OSError:
                                    pass
                            raise
                        if swapped is not None:
                            self._remove_path_quiet(swapped)
                        turn.moved_backups.pop(src_p, None)
                        turn.moved_dir_children.pop(src_p, None)
                        turn.recreated_move_sources.discard(src_p)
                        dst_snap = turn.snapshots.get(dst_p)
                        logs.append(f"  ✓ 已无损移回 {src_p}")
                        if not dst_location.exists() and (dst_snap is None or not dst_snap.existed):
                            done_paths.append(dst_p)
                            handled_by_move.add(dst_p)
                        if src_p not in earlier_dsts_by_idx[idx]:
                            done_paths.append(src_p)
                            handled_by_move.add(src_p)
                            if src_location.is_dir():
                                # 源目录移回后，其后在重建目录内新增/改写的子项快照不可再用于覆盖原目录
                                src_idx = mutated_index[src_p]
                                for child_p in turn.mutated_paths:
                                    if src_p in child_p.parents and mutated_index[child_p] > src_idx:
                                        done_paths.append(child_p)
                                        handled_by_move.add(child_p)
                    else:
                        logs.append(f"  ! 快照不完整且无法直接移回：{src_p} <- {dst_p}")
                        failed_paths.extend([dst_p, src_p])
                        failed_set.update([dst_p, src_p])
                        handled_by_move.update([dst_p, src_p])
                        all_ok = False
                except OSError as exc:
                    logs.append(f"  ✗ 反向移回失败 {src_p} <- {dst_p}: {exc}")
                    failed_paths.extend([dst_p, src_p])
                    failed_set.update([dst_p, src_p])
                    handled_by_move.update([dst_p, src_p])
                    all_ok = False

            for path in list(reversed(turn.mutated_paths)):
                if path in handled_by_move:
                    continue
                if not self._restore_single_path(turn, path, logs, done_paths, failed_paths):
                    all_ok = False

            with self._lock:
                if not failed_paths:
                    self._cleanup_turn_trash(turn)
                    if self._history and self._history[-1] is turn:
                        self._history.pop()
                    elif turn in self._history:
                        self._history.remove(turn)
                    if self._current_turn is turn:
                        self._current_turn = None
                else:
                    # 仅剔除已完成路径并保留栈顶检查点，方便解除占用后直接重试
                    done_set = set(done_paths)
                    turn.mutated_paths = [p for p in turn.mutated_paths if p not in done_set]
                    turn.move_pairs = [
                        (s, d) for s, d in turn.move_pairs
                        if not (s in done_set and d in done_set)
                    ]
                    for p in done_set:
                        turn.snapshots.pop(p, None)
                        turn.dir_files.pop(p, None)
                    # 父目录与子文件可能共用一份清单。仅保留重试需要的路径，包含部分恢复结果。
                    turn.after_states.clear()
                    for p in turn.mutated_paths:
                        _merge_disk_state(turn.after_states, p, _capture_disk_state(p))
                    logs.append("  ! 部分文件恢复失败，检查点已保留，解除占用后可重试 /undo。")
                    break

        return all_ok, logs
