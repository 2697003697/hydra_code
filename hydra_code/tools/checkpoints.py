"""
文件级轮次快照与回滚管理器。
在写/改/删/移/复制工具执行前捕获目标文件快照，支撑 `/diff` 预览与 `/undo` 一键回滚。
"""

import difflib
import hashlib
import os
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

MAX_SNAPSHOT_FILE_BYTES = 2 * 1024 * 1024   # 单文件快照上限 2 MB
MAX_DIR_SNAPSHOT_FILES = 50                 # 目录删除快照最多保存 50 个文件
MAX_DIR_SNAPSHOT_BYTES = 5 * 1024 * 1024    # 目录删除快照总上限 5 MB
MUTATING_TOOLS = frozenset({
    "write_file", "edit_file", "delete_file", "move_file", "copy_file", "create_directory",
})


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
    after_states: dict[Path, tuple[str, Optional[str]]] = field(default_factory=dict)
    # 记录目录移动的 (src, actual_dst)，便于超限大目录无损反向移回
    move_pairs: list[tuple[Path, Path]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.timestamp:
            self.timestamp = datetime.now().strftime("%H:%M:%S")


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


def _extract_target_paths(tool_name: str, args: dict[str, Any], working_dir: str) -> list[Path]:
    """从工具参数中提取可能被修改的工作区路径列表。"""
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

    if tool_name == "move_file":
        src = args.get("source")
        dst = args.get("destination")
        src_resolved = _safe_target_path(src, working_dir) if isinstance(src, str) and src else None
        dst_resolved = _safe_target_path(dst, working_dir) if isinstance(dst, str) and dst else None
        _add_path(src_resolved)
        if (
            src_resolved is not None
            and dst_resolved is not None
            and src_resolved.exists()
            and dst_resolved.exists()
            and dst_resolved.is_dir()
            and dst_resolved != src_resolved
        ):
            # shutil.move(src, existing_dir) 会将源项移入 existing_dir/src.name，避免回滚误删已有目录
            _add_path(_safe_target_path(str(dst_resolved / src_resolved.name), working_dir))
        else:
            _add_path(dst_resolved)
        return paths

    if tool_name == "create_directory":
        raw_dir = args.get("directory_path") or args.get("path")
        if isinstance(raw_dir, str) and raw_dir:
            target = _safe_target_path(raw_dir, working_dir)
            if target is not None and target != base:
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
        src_resolved = _safe_target_path(src, working_dir) if isinstance(src, str) and src else None
        dst_resolved = _safe_target_path(dst, working_dir) if isinstance(dst, str) and dst else None
        if (
            src_resolved is not None
            and dst_resolved is not None
            and src_resolved.exists()
            and src_resolved.is_file()
            and dst_resolved.exists()
            and dst_resolved.is_dir()
        ):
            _add_path(_safe_target_path(str(dst_resolved / src_resolved.name), working_dir))
        else:
            _add_path(dst_resolved)
        return paths

    for raw in raw_targets:
        _add_path(_safe_target_path(raw, working_dir))
    return paths


def _capture_disk_state(path: Path) -> tuple[str, Optional[str]]:
    """采样磁盘路径状态 `(missing/dir/file/unknown, sha256)`，目录同步计算内容摘要。"""
    try:
        if not path.exists():
            return ("missing", None)
        if path.is_dir():
            hasher = hashlib.sha256()
            file_count = 0
            total_bytes = 0
            for root, dirs, files in os.walk(path, followlinks=False):
                dirs.sort()
                files.sort()
                root_p = Path(root)
                rel_dir = root_p.relative_to(path).as_posix()
                hasher.update(f"D:{rel_dir}\0".encode("utf-8"))
                for name in files:
                    file_count += 1
                    if file_count > MAX_DIR_SNAPSHOT_FILES:
                        return ("unknown", None)
                    fp = root_p / name
                    if fp.is_symlink():
                        hasher.update(f"L:{fp.relative_to(path).as_posix()}\0".encode("utf-8"))
                        continue
                    size = fp.stat().st_size
                    if size > MAX_SNAPSHOT_FILE_BYTES or total_bytes + size > MAX_DIR_SNAPSHOT_BYTES:
                        return ("unknown", None)
                    total_bytes += size
                    file_digest = hashlib.sha256(fp.read_bytes()).hexdigest()
                    hasher.update(f"F:{fp.relative_to(path).as_posix()}:{file_digest}\0".encode("utf-8"))
            return ("dir", hasher.hexdigest())
        st = path.stat()
        size = st.st_size
        if size > MAX_SNAPSHOT_FILE_BYTES:
            return ("large_file", f"{size}:{st.st_mtime_ns}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return ("file", digest)
    except OSError:
        return ("unknown", None)


def _snapshot_single_file(path: Path) -> FileSnapshot:
    """捕获单个文件的原始字节快照。"""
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
    for root, dirs, files in os.walk(dir_path):
        root_path = Path(root)
        if root_path != dir_path and not dirs and not files:
            captured.append(FileSnapshot(path=root_path, existed=True, is_dir=True))
            continue
        for name in files:
            file_path = root_path / name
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

    def begin_turn(self, label: str = "") -> None:
        """开启新的待记录轮次（仅在发生真实成功修改后才会进入历史栈）。"""
        with self._lock:
            self._current_turn = TurnCheckpoint(label=(label or "").strip())

    def capture_before(self, tool_name: str, args: dict[str, Any], working_dir: str) -> list[Path]:
        """在变更工具执行前，为当前轮次内首次触及的目标路径保存快照。"""
        paths = _extract_target_paths(tool_name, args, working_dir)
        if not paths:
            return []
        with self._lock:
            if self._current_turn is None:
                self._current_turn = TurnCheckpoint(label=tool_name)
            turn = self._current_turn
            for path in paths:
                if path not in turn.snapshots:
                    snap = _snapshot_single_file(path)
                    turn.snapshots[path] = snap
                    if tool_name in ("delete_file", "move_file") and snap.existed and snap.is_dir:
                        turn.dir_files[path] = _snapshot_directory(path)
            if tool_name == "move_file" and len(paths) == 2:
                src_p, dst_p = paths[0], paths[1]
                src_snap = turn.snapshots.get(src_p)
                is_chained = any(prev_dst == src_p for _, prev_dst in turn.move_pairs)
                if src_p != dst_p and ((src_snap and src_snap.existed) or is_chained):
                    pair = (src_p, dst_p)
                    if pair not in turn.move_pairs:
                        turn.move_pairs.append(pair)
        return paths

    def mark_mutated(self, paths: list[Path]) -> None:
        """工具执行成功后将受影响路径登记到当前轮次，并确保检查点已入栈。"""
        if not paths:
            return
        with self._lock:
            if self._current_turn is None:
                return
            turn = self._current_turn
            for path in paths:
                if path not in turn.mutated_paths:
                    turn.mutated_paths.append(path)
                turn.after_states[path] = _capture_disk_state(path)
            if not self._history or self._history[-1] is not turn:
                self._history.append(turn)
                if len(self._history) > self.max_checkpoints:
                    self._history = self._history[-self.max_checkpoints:]

    @property
    def checkpoint_count(self) -> int:
        with self._lock:
            return len(self._history)

    def clear(self) -> None:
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
        for path, snap in items:
            try:
                rel = str(path.relative_to(base))
            except ValueError:
                rel = str(path)

            if snap.skipped_reason:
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
                    after_text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    results.append((rel, status, ["（无法读取新建文件）"]))
                    continue
            elif snap.existed and not exists_now:
                status = "deleted"
                before_text = (snap.content or b"").decode("utf-8", errors="replace")
                after_text = ""
            elif snap.existed and exists_now:
                before_bytes = snap.content or b""
                try:
                    after_bytes = path.read_bytes()
                except OSError:
                    results.append((rel, "modified", ["（无法读取当前文件）"]))
                    continue
                if before_bytes == after_bytes:
                    continue
                if b"\x00" in before_bytes[:8192] or b"\x00" in after_bytes[:8192]:
                    results.append((rel, "modified", ["（二进制文件已变更）"]))
                    continue
                status = "modified"
                before_text = before_bytes.decode("utf-8", errors="replace")
                after_text = after_bytes.decode("utf-8", errors="replace")
            else:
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

    def undo(self, steps: int = 1, *, force: bool = False) -> tuple[bool, list[str]]:
        """弹出最近 `steps` 个检查点并按逆序恢复磁盘文件状态。"""
        if steps <= 0:
            return False, ["回滚步数必须为正整数。"]

        with self._lock:
            if not self._history:
                return False, ["当前没有可回滚的文件变更记录。"]
            actual_steps = min(steps, len(self._history))
            if not force:
                targets = list(reversed(self._history[-actual_steps:]))
                expected_states: dict[Path, tuple[str, Optional[str]]] = {}
                for turn in targets:
                    for path in reversed(turn.mutated_paths):
                        if path in expected_states:
                            continue
                        state = turn.after_states.get(path)
                        if state is not None and state[0] != "unknown":
                            expected_states[path] = state
                conflicts = [
                    path for path, expected in expected_states.items()
                    if _capture_disk_state(path) != expected
                ]
                if conflicts:
                    logs = ["检测到以下文件在变更后已被外部修改，已取消回滚："]
                    for p in conflicts:
                        logs.append(f"  ! {p}")
                    logs.append("如需强制覆盖，请使用 /undo --force（或 /undo <步数> --force）。")
                    return False, logs
            targets = list(reversed(self._history[-actual_steps:]))

        logs: list[str] = []
        all_ok = True
        for turn in targets:
            label_info = f"（{turn.label}）" if turn.label else ""
            logs.append(f"回滚检查点 [{turn.timestamp}]{label_info}:")
            done_paths: list[Path] = []
            failed_paths: list[Path] = []
            # 快照不完整的移动（含大单文件、大目录及链式移动）必须反向移回，避免先删目标导致唯一副本丢失
            handled_by_move: set[Path] = set()
            lossless_sources: set[Path] = set()
            lossless_pairs: list[tuple[Path, Path]] = []
            for src_p, dst_p in turn.move_pairs:
                src_snap = turn.snapshots.get(src_p)
                incomplete = src_p in lossless_sources
                if not incomplete and src_snap is not None and src_snap.existed:
                    if src_snap.is_dir:
                        incomplete = any(
                            child.skipped_reason for child in turn.dir_files.get(src_p, [])
                        )
                    else:
                        incomplete = bool(src_snap.skipped_reason)
                if incomplete:
                    lossless_pairs.append((src_p, dst_p))
                    lossless_sources.add(dst_p)

            earlier_dsts_by_idx: list[set[Path]] = []
            seen_dsts: set[Path] = set()
            for _, dst_p in lossless_pairs:
                earlier_dsts_by_idx.append(set(seen_dsts))
                seen_dsts.add(dst_p)

            failed_set: set[Path] = set()
            for idx in range(len(lossless_pairs) - 1, -1, -1):
                src_p, dst_p = lossless_pairs[idx]
                if src_p not in turn.mutated_paths or dst_p not in turn.mutated_paths:
                    continue
                if dst_p in failed_set:
                    failed_paths.extend([dst_p, src_p])
                    failed_set.update([dst_p, src_p])
                    handled_by_move.update([dst_p, src_p])
                    all_ok = False
                    continue
                try:
                    if dst_p.exists() and not src_p.exists():
                        src_p.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(dst_p), str(src_p))
                        dst_snap = turn.snapshots.get(dst_p)
                        logs.append(f"  ✓ 已无损移回 {src_p}")
                        if dst_snap is None or not dst_snap.existed:
                            done_paths.append(dst_p)
                            handled_by_move.add(dst_p)
                        if src_p not in earlier_dsts_by_idx[idx]:
                            done_paths.append(src_p)
                            handled_by_move.add(src_p)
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
                snap = turn.snapshots.get(path)
                if snap is None:
                    done_paths.append(path)
                    continue
                if snap.skipped_reason:
                    logs.append(f"  ! 跳过 {path}: {snap.skipped_reason}")
                    all_ok = False
                    done_paths.append(path)
                    continue
                try:
                    if snap.is_dir:
                        dir_snaps = turn.dir_files.get(path, [])
                        if snap.existed:
                            # 重试时目录可能已由上次部分恢复创建，必须继续逐项写回快照内容
                            if path.exists() and not path.is_dir():
                                path.unlink()
                            path.mkdir(parents=True, exist_ok=True)
                            restored = 0
                            for child in dir_snaps:
                                if child.skipped_reason:
                                    logs.append(f"  ! 未完整恢复 {child.path}: {child.skipped_reason}")
                                    all_ok = False
                                    continue
                                if child.is_dir:
                                    child.path.mkdir(parents=True, exist_ok=True)
                                    continue
                                if child.content is not None:
                                    child.path.parent.mkdir(parents=True, exist_ok=True)
                                    child.path.write_bytes(child.content)
                                    restored += 1
                            logs.append(f"  ✓ 已恢复目录 {path}（{restored} 个文件）")
                        elif path.exists():
                            shutil.rmtree(path)
                            logs.append(f"  ✓ 已移除新建目录 {path}")
                        done_paths.append(path)
                        continue

                    if not snap.existed:
                        if path.exists():
                            if path.is_dir():
                                shutil.rmtree(path)
                            else:
                                path.unlink()
                            logs.append(f"  ✓ 已移除新建文件 {path}")
                    elif snap.content is not None:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(snap.content)
                        logs.append(f"  ✓ 已恢复 {path}")
                    done_paths.append(path)
                except OSError as exc:
                    logs.append(f"  ✗ 恢复失败 {path}: {exc}")
                    failed_paths.append(path)
                    all_ok = False

            with self._lock:
                if not failed_paths:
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
                        turn.after_states.pop(p, None)
                        turn.dir_files.pop(p, None)
                    for p in failed_paths:
                        fp_snap = turn.snapshots.get(p)
                        if fp_snap and fp_snap.is_dir and fp_snap.existed and p.is_dir():
                            turn.after_states[p] = _capture_disk_state(p)
                    logs.append("  ! 部分文件恢复失败，检查点已保留，解除占用后可重试 /undo。")
                    break

        return all_ok, logs
