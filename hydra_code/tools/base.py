"""工具基类、风险分级评估与会话级统一执行门禁。"""

import asyncio
import hashlib
import json
import re
import shutil
import tempfile
import threading
import uuid
from abc import ABC, abstractmethod
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from weakref import WeakValueDictionary

from ..clients.base import Message, Role, ToolCall, ToolDefinition
from ..todo import TaskStatus
from ..ui import ui
from .checkpoints import MUTATING_TOOLS, CheckpointManager, _extract_target_paths
from .command_guard import (
    assess_command_risk,
    create_git_safety_snapshot,
    extract_command_prefix,
    is_auto_safe_command,
    is_readonly_command,
    resolve_readonly_command,
)

# 本地只读工具默认免确认（fetch_url 会访问外网，仍需用户确认）
READ_ONLY_TOOLS = frozenset({
    "read_file",
    "list_directory",
    "search_files",
    "search_code",
    "get_file_info",
    "todo_write",
    "check_command",
})

MAX_TOOL_OUTPUT_CHARS = 8000
TOOL_PREVIEW_HEAD_CHARS = 3200
TOOL_PREVIEW_TAIL_CHARS = 3600

_SENSITIVE_FILENAMES = frozenset({
    ".env", ".hydra-code", ".netrc", ".npmrc", ".pypirc",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials.json",
})
_SENSITIVE_SAFE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_SENSITIVE_EXTS = frozenset({".pem", ".key", ".p12", ".pfx"})


def _is_sensitive_file_path(raw_path: str) -> bool:
    """识别疑似含 API 密钥、私钥或凭据的敏感文件。"""
    if not raw_path or not isinstance(raw_path, str):
        return False
    # 剥离 Windows 允许的尾部点号和空格，防止 id_rsa. 或 ".env " 绕过文件名匹配
    name = raw_path.replace("\\", "/").rsplit("/", 1)[-1].rstrip(". ").lower()
    if not name:
        return False
    if name in _SENSITIVE_FILENAMES:
        return True
    if name.startswith(".env.") and not name.endswith(_SENSITIVE_SAFE_SUFFIXES):
        return True
    for ext in _SENSITIVE_EXTS:
        if name.endswith(ext):
            return True
    return False


def _targets_sensitive_file(raw_path: str, working_dir: str = "") -> bool:
    """同时检查字面文件名与符号链接解析后的真实目标路径是否命中敏感文件。"""
    if not raw_path or not isinstance(raw_path, str):
        return False
    if _is_sensitive_file_path(raw_path):
        return True
    if working_dir:
        p = Path(raw_path)
        if not p.is_absolute():
            p = Path(working_dir) / p
        try:
            resolved = p.resolve()
        except OSError:
            return False
        if _is_sensitive_file_path(str(resolved)):
            return True
    return False


def _is_sensitive_tool_call(name: str, args: dict[str, Any], working_dir: str = "") -> bool:
    if name == "read_file":
        return _targets_sensitive_file(str(args.get("file_path") or args.get("path") or ""), working_dir)
    if name == "search_code":
        return _targets_sensitive_file(str(args.get("path") or ""), working_dir)
    if name in ("copy_file", "move_file"):
        return _targets_sensitive_file(str(args.get("source") or ""), working_dir)
    return False


def get_session_allow_scope(
    name: str,
    args: dict[str, Any],
    working_dir: str = "",
) -> tuple[str, str]:
    """返回 `(会话授权键, 面向用户的授权范围说明)`。"""
    if name != "run_command":
        if _is_sensitive_tool_call(name, args, working_dir):
            target = str(args.get("file_path") or args.get("path") or args.get("source") or "").strip()
            return f"{name}:sensitive:{target.lower()}", f"敏感文件工具「{name}({target})」"
        return name, f"工具「{name}」"
    cmd = str(args.get("command") or "").strip()
    prefix = extract_command_prefix(cmd)
    if not prefix:
        return f"run_command:exact:{cmd}", "该精确命令"
    return f"run_command:prefix:{prefix.lower()}", f"命令「{prefix} *」"


def _compute_file_fingerprint(path: Path) -> Optional[tuple[int, int, str]]:
    """计算文件乐观锁指纹 `(mtime_ns, size, sha256)`。"""
    try:
        if not path.is_file():
            return None
        st = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(256 * 1024), b""):
                digest.update(block)
        after = path.stat()
        if (st.st_mtime_ns, st.st_size, st.st_ino) != (
            after.st_mtime_ns, after.st_size, after.st_ino
        ):
            return None
        return (st.st_mtime_ns, st.st_size, digest.hexdigest())
    except OSError:
        return None


def _resolve_target_path(args: dict[str, Any], working_dir: str) -> tuple[str, Optional[Path]]:
    raw = args.get("file_path") or args.get("path") or args.get("source") or ""
    if not isinstance(raw, str) or not raw.strip():
        return "", None
    p = Path(raw)
    if not p.is_absolute():
        p = Path(working_dir) / p
    try:
        return raw, p.resolve()
    except OSError:
        return raw, None


def assess_tool_risk(name: str, args: dict[str, Any], working_dir: str) -> tuple[str, str]:
    """评估工具调用风险等级，返回 `(等级, 风险说明)`。

    等级取值：
    - `"readonly"`：纯本地只读工具或无副作用只读查询命令；
    - `"standard"`：常规写/改/移动/复制/网络/普通命令；
    - `"high"`：删除文件或目录、匹配高危正则的终端命令。
    """
    if name == "read_file":
        target = str(args.get("file_path") or args.get("path") or "")
        if _targets_sensitive_file(target, working_dir):
            return "standard", "读取疑似包含密钥或凭据的敏感文件"
        return "readonly", ""

    if name == "search_code":
        target = str(args.get("path") or "")
        if target and _targets_sensitive_file(target, working_dir):
            return "standard", "搜索疑似包含密钥或凭据的敏感文件"
        return "readonly", ""

    if name in ("copy_file", "move_file"):
        source = str(args.get("source") or "")
        if source and _targets_sensitive_file(source, working_dir):
            return "standard", "操作疑似包含密钥或凭据的敏感文件"
        return "standard", ""

    if name in READ_ONLY_TOOLS:
        return "readonly", ""

    if name == "delete_file":
        target = args.get("file_path") or args.get("path") or ""
        if isinstance(target, str) and target:
            try:
                p = Path(target)
                if not p.is_absolute():
                    p = Path(working_dir) / p
                if p.exists() and p.is_dir():
                    return "high", "递归删除目录（不可恢复）"
            except OSError:
                pass
        return "high", "删除文件"

    if name == "run_command":
        cmd = str(args.get("command") or "")
        return assess_command_risk(
            cmd,
            working_dir,
            background=(args.get("background") is True),
        )

    return "standard", ""


@dataclass
class ToolResult:
    success: bool
    output: str
    error: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_message(self, call_id: str) -> Message:
        content = self.output if self.success else f"Error: {self.error or self.output}"
        meta = self.metadata if isinstance(self.metadata, dict) else {}
        if len(content) > MAX_TOOL_OUTPUT_CHARS:
            total_chars = len(content)
            total_lines = content.count("\n") + 1
            spill_path = meta.get("spill_path")
            if spill_path:
                marker = (
                    f"\n\n... [输出共 {total_chars} 字符 / {total_lines} 行，中间已省略；"
                    f'完整内容已保存至: {spill_path}，可使用 read_file(file_path="{spill_path}", '
                    f"offset=1, limit=200) 分页查看] ...\n\n"
                )
            else:
                marker = (
                    f"\n\n... [内容已截断，原始长度 {total_chars} 字符 / {total_lines} 行] ...\n\n"
                )
            content = content[:TOOL_PREVIEW_HEAD_CHARS] + marker + content[-TOOL_PREVIEW_TAIL_CHARS:]
        return Message(
            role=Role.TOOL,
            content=content,
            tool_call_id=call_id,
            tool_success=self.success,
            tool_metadata={
                key: meta[key]
                for key in ("read_path", "read_range", "file_digest", "command_state", "waiting", "spill_path")
                if key in meta
            },
        )


def tool_changed_workspace(name: str, result: ToolResult) -> bool:
    """命令执行成功不代表文件有变更，读回时用文件指纹识别外部修改。"""
    if not result.success:
        return False
    meta = result.metadata if isinstance(result.metadata, dict) else {}
    return name in MUTATING_TOOLS and meta.get("changed") is not False


class Tool(ABC):
    name: str
    description: str

    @abstractmethod
    def get_definition(self) -> ToolDefinition:
        pass

    @abstractmethod
    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        pass


@dataclass(frozen=True)
class FileWriteGuard:
    """本次写入获批的目标版本。None 表示原本不存在，区别于空文件。"""

    path: Path
    digest: Optional[str]
    cancelled: threading.Event = field(default_factory=threading.Event)

    def verify(self, path: Path) -> None:
        if self.cancelled.is_set():
            raise OSError("写入已取消。")
        unchanged = path.resolve() == self.path
        if unchanged and self.digest is None:
            unchanged = not path.exists()
        elif unchanged:
            current = _compute_file_fingerprint(path)
            unchanged = current is not None and current[2] == self.digest
        if not unchanged:
            raise OSError(f"文件 '{path}' 已被修改，请重新调用 read_file 核对内容后再写入。")
        if self.cancelled.is_set():
            raise OSError("写入已取消。")


class _CancelledAfterCommit(asyncio.CancelledError):
    """调用方取消时文件已落盘，检查点已登记。"""


class FileWriteTool(Tool):
    """支持在原子替换前校验版本的写入工具。版本信息独立于模型参数传递。"""

    async def execute(
        self, arguments: dict[str, Any], working_dir: str, *, guard: Optional[FileWriteGuard] = None
    ) -> ToolResult:
        return await asyncio.to_thread(self._execute_sync, arguments, working_dir, guard=guard)

    @abstractmethod
    def _execute_sync(
        self, arguments: dict[str, Any], working_dir: str, *, guard: Optional[FileWriteGuard] = None
    ) -> ToolResult:
        pass


VALID_PERMISSION_MODES: tuple[str, ...] = ("plan", "review", "auto", "turbo")
# 自动模式下常规操作除读取敏感文件外均免确认，高危操作仍强制确认
AUTO_CONFIRM_STANDARD_TOOLS: frozenset[str] = frozenset({
    "read_file",
})


class ToolRegistry:
    def __init__(
        self,
        *,
        auto_approve: bool = False,
        auto_approve_readonly: bool = True,
        interactive: bool = True,
        enforce_read_before_write: bool = True,
    ):
        self._tools: dict[str, Tool] = {}
        self._auto_approve = auto_approve is True
        self._auto_approve_edits = False
        self.auto_approve_readonly = auto_approve_readonly is True
        self.interactive = interactive is True
        self.enforce_read_before_write = enforce_read_before_write is True
        self._approval_lock = asyncio.Lock()
        self._file_locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()
        self._denied: set[tuple[str, str]] = set()
        self._session_allowed_tools: set[str] = set()
        self._plan_mode: bool = False
        self._pre_plan_permission_mode: str = "turbo" if self._auto_approve else "review"
        self._read_snapshots: dict[str, tuple[int, int, str]] = {}
        self._spill_dir: Optional[Path] = None
        self._state_lock = threading.Lock()
        self.checkpoints = CheckpointManager()

    @property
    def auto_approve(self) -> bool:
        return self._auto_approve

    @auto_approve.setter
    def auto_approve(self, enabled: bool) -> None:
        flag = enabled is True
        self._auto_approve = flag
        if flag:
            self._plan_mode = False
            self._auto_approve_edits = False

    @property
    def plan_mode(self) -> bool:
        return self._plan_mode

    @plan_mode.setter
    def plan_mode(self, enabled: bool) -> None:
        flag = enabled is True
        if flag:
            if not self._plan_mode:
                self._pre_plan_permission_mode = self.permission_mode
            self._plan_mode = True
            self._auto_approve = False
            self._auto_approve_edits = False
        elif self._plan_mode:
            restore = (
                self._pre_plan_permission_mode
                if self._pre_plan_permission_mode != "plan"
                else "review"
            )
            self.permission_mode = restore

    @property
    def permission_mode(self) -> str:
        if self._plan_mode:
            return "plan"
        if self._auto_approve:
            return "turbo"
        if self._auto_approve_edits:
            return "auto"
        return "review"

    @permission_mode.setter
    def permission_mode(self, mode: str) -> None:
        normalized = str(mode or "").strip().lower()
        if normalized == "plan":
            if not self._plan_mode:
                self._pre_plan_permission_mode = self.permission_mode
            self._plan_mode = True
            self._auto_approve = False
            self._auto_approve_edits = False
        elif normalized == "review":
            self._plan_mode = False
            self._auto_approve = False
            self._auto_approve_edits = False
        elif normalized == "auto":
            self._plan_mode = False
            self._auto_approve = False
            self._auto_approve_edits = True
        elif normalized == "turbo":
            self._plan_mode = False
            self._auto_approve = True
            self._auto_approve_edits = False
        else:
            raise ValueError(f"不支持的权限模式：{mode}")

    def _spill_large_output(self, call_id: str, result: ToolResult) -> None:
        """超长工具输出落盘到会话临时目录，供模型通过 read_file 分页回读。"""
        content = result.output if result.success else f"Error: {result.error or result.output}"
        if len(content) <= MAX_TOOL_OUTPUT_CHARS:
            return
        if not isinstance(result.metadata, dict):
            result.metadata = {}
        if result.metadata.get("spill_path"):
            return
        try:
            with self._state_lock:
                if self._spill_dir is None or not self._spill_dir.exists():
                    from .file_tools import register_extra_read_dir

                    self._spill_dir = Path(tempfile.mkdtemp(prefix="hydra-tool-out-")).resolve()
                    register_extra_read_dir(self._spill_dir)
                spill_dir = self._spill_dir
            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", call_id or "out")[:48] or "out"
            file_path = spill_dir / f"{safe_id}-{uuid.uuid4().hex[:6]}.txt"
            file_path.write_text(content, encoding="utf-8")
            result.metadata["spill_path"] = str(file_path)
        except OSError:
            pass

    def cleanup_spill_dir(self) -> None:
        """删除当前会话的落盘临时目录并撤销只读白名单授权。"""
        with self._state_lock:
            if self._spill_dir is None:
                return
            spill_dir = self._spill_dir
            self._spill_dir = None
        from .file_tools import unregister_extra_read_dir

        unregister_extra_read_dir(spill_dir)
        shutil.rmtree(spill_dir, ignore_errors=True)

    async def aclose(self) -> None:
        """释放工具落盘目录、临时回收区与已登记的后台命令进程。"""
        self.cleanup_spill_dir()
        self.checkpoints.cleanup_trash()
        seen_managers: set[int] = set()
        for tool in self._tools.values():
            mgr = getattr(tool, "job_manager", None)
            if mgr is None or id(mgr) in seen_managers:
                continue
            seen_managers.add(id(mgr))
            cleanup = getattr(mgr, "cleanup_all", None)
            if callable(cleanup):
                res = cleanup()
                if asyncio.iscoroutine(res):
                    await res

    def register(self, tool: Tool) -> None:
        if hasattr(tool, "checkpoints") and getattr(tool, "checkpoints") is None:
            setattr(tool, "checkpoints", self.checkpoints)
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def get_all_definitions(self) -> list[ToolDefinition]:
        if self.plan_mode:
            return [
                tool.get_definition()
                for tool in self._tools.values()
                if tool.name in READ_ONLY_TOOLS
            ]
        return [tool.get_definition() for tool in self._tools.values()]

    def list_tools(self) -> list[str]:
        return list(self._tools.keys())

    def begin_turn(self, label: str = "") -> None:
        self._denied.clear()
        self.reset_todo()
        self.checkpoints.begin_turn(label)

    def reset_todo(self) -> None:
        tool = self._tools.get("todo_write")
        todo_list = getattr(tool, "todo_list", None)
        if todo_list is not None and hasattr(todo_list, "clear"):
            todo_list.clear()

    def finalize_todo(self, *, succeeded: bool = True) -> bool:
        """回合结束时收口遗留的进行中或待办项，避免清单停留在半完成状态。"""
        tool = self._tools.get("todo_write")
        todo_list = getattr(tool, "todo_list", None)
        items = getattr(todo_list, "items", None)
        if not items:
            return False

        changed = False
        for item in items:
            if succeeded:
                if item.status in (TaskStatus.IN_PROGRESS, TaskStatus.PENDING):
                    item.status = TaskStatus.COMPLETED
                    changed = True
            elif item.status == TaskStatus.IN_PROGRESS:
                item.status = TaskStatus.FAILED
                changed = True

        if changed:
            ui.print_todo_list(todo_list)
        return changed

    def _can_run_concurrently(self, call: ToolCall, working_dir: str) -> bool:
        if call.parse_error or not isinstance(call.arguments, dict):
            return False
        if call.name == "todo_write":
            return False
        if self.get(call.name) is None:
            return False
        risk_level, _ = assess_tool_risk(call.name, call.arguments, working_dir)
        return risk_level == "readonly" and not self._needs_approval(
            call.name, risk_level, call.arguments, working_dir
        )

    async def execute_batch(
        self,
        calls: list[ToolCall],
        working_dir: str,
        role: str,
        *,
        max_concurrency: int = 6,
    ) -> list[ToolResult]:
        """对连续的本地免确认只读工具并发执行，非只读与需确认调用保持顺序屏障。"""
        if not calls:
            return []
        results: list[Optional[ToolResult]] = [None] * len(calls)
        semaphore = asyncio.Semaphore(max(1, max_concurrency))

        async def _run_limited(call: ToolCall) -> ToolResult:
            async with semaphore:
                return await self.execute(call, working_dir, role=role)

        idx = 0
        total = len(calls)
        while idx < total:
            if not self._can_run_concurrently(calls[idx], working_dir):
                results[idx] = await self.execute(calls[idx], working_dir, role=role)
                idx += 1
                continue
            end = idx + 1
            while end < total and self._can_run_concurrently(calls[end], working_dir):
                end += 1
            if end - idx == 1:
                results[idx] = await self.execute(calls[idx], working_dir, role=role)
            else:
                batch_results = await asyncio.gather(
                    *(_run_limited(calls[pos]) for pos in range(idx, end))
                )
                for offset, res in enumerate(batch_results):
                    results[idx + offset] = res
            idx = end

        return [
            r if r is not None else ToolResult(False, "", "Tool execution did not produce a result.")
            for r in results
        ]

    def _needs_approval(
        self,
        tool_name: str,
        risk_level: str,
        args: Optional[dict[str, Any]] = None,
        working_dir: str = "",
    ) -> bool:
        if self.auto_approve is True:
            return False
        if risk_level == "readonly" and self.auto_approve_readonly:
            return False
        # 高危操作绝不允许通过本会话“记住常规工具/命令前缀”或自动模式跳过确认
        if risk_level == "standard":
            sensitive = _is_sensitive_tool_call(tool_name, args or {}, working_dir)
            if not sensitive and self._auto_approve_edits and tool_name not in AUTO_CONFIRM_STANDARD_TOOLS:
                if tool_name == "run_command":
                    cmd_args = args or {}
                    cmd = str(cmd_args.get("command") or "")
                    if cmd_args.get("background") is not True and is_auto_safe_command(cmd, working_dir):
                        return False
                else:
                    return False
            scope_key, _ = get_session_allow_scope(tool_name, args or {}, working_dir)
            if scope_key in self._session_allowed_tools:
                return False
            if not sensitive and tool_name in self._session_allowed_tools:
                return False
        return True

    def mark_file_read(self, file_path: str, working_dir: str) -> None:
        """登记通过 @文件 等渠道已注入上下文的文件指纹，视为已读。"""
        _, resolved = _resolve_target_path({"file_path": file_path}, working_dir)
        if resolved is None or not resolved.is_file():
            return
        fp = _compute_file_fingerprint(resolved)
        if fp is not None:
            with self._state_lock:
                self._read_snapshots[str(resolved)] = fp

    def _prepare_write(self, call: ToolCall, working_dir: str) -> Optional[FileWriteGuard]:
        """校验读取指纹并固定审批前的版本，避免并发读取刷新指纹后旧写入仍被放行。"""
        if call.name not in ("edit_file", "write_file"):
            return None
        target_arg, resolved = _resolve_target_path(call.arguments, working_dir)
        if resolved is None:
            return None
        if not resolved.is_relative_to(Path(working_dir).resolve()):
            raise OSError(f"Path traversal denied: {target_arg} is outside working directory")
        if not resolved.exists():
            return FileWriteGuard(resolved, None)
        if not resolved.is_file():
            raise OSError(f"Not a file: {target_arg}")
        key = str(resolved)
        with self._state_lock:
            saved = self._read_snapshots.get(key)
        current = _compute_file_fingerprint(resolved)
        if saved is None and self.enforce_read_before_write and current and current[1]:
            raise OSError(
                f"请先调用 read_file 读取现有文件 '{target_arg}' 核对当前内容后再执行 {call.name}，"
                "避免凭印象盲改。"
            )
        if current is None or (saved is not None and current[2] != saved[2]):
            raise OSError(
                f"文件 '{target_arg}' 自上次 read_file 后已被外部或其他任务修改，已拒绝盲写。"
                "请先重新调用 read_file 查看最新内容后再修改。"
            )
        return FileWriteGuard(resolved, current[2])

    def _check_write_preconditions(self, call: ToolCall, working_dir: str) -> Optional[str]:
        try:
            self._prepare_write(call, working_dir)
        except OSError as exc:
            return str(exc)
        return None

    def _check_stale_file(self, call: ToolCall, working_dir: str) -> Optional[str]:
        return self._check_write_preconditions(call, working_dir)

    def _update_snapshot_after_tool(self, call: ToolCall, working_dir: str, result: ToolResult) -> None:
        _, resolved = _resolve_target_path(call.arguments, working_dir)
        if resolved is None:
            return
        key = str(resolved)
        if call.name in ("read_file", "write_file", "edit_file"):
            fp = _compute_file_fingerprint(resolved)
            if fp is not None:
                with self._state_lock:
                    self._read_snapshots[key] = fp
                if isinstance(result.metadata, dict):
                    result.metadata["file_digest"] = fp[2]
        elif call.name in ("delete_file", "move_file"):
            with self._state_lock:
                self._read_snapshots.pop(key, None)

    async def _execute_mutation(
        self, tool: Tool, call: ToolCall, working_dir: str, guard: Optional[FileWriteGuard]
    ) -> ToolResult:
        """同一路径串行提交。取消等待不会终止线程，必须等到实际结果和检查点一致。"""
        try:
            paths = await asyncio.to_thread(
                _extract_target_paths, call.name, call.arguments, working_dir, strict=True
            )
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        cancelled = guard.cancelled if guard else threading.Event()

        async def commit() -> ToolResult:
            if guard:
                await asyncio.to_thread(guard.verify, guard.path)
            try:
                captured = await asyncio.to_thread(
                    self.checkpoints.capture_before, call.name, call.arguments, working_dir
                )
            except ValueError as exc:
                return ToolResult(False, "", str(exc))
            except OSError as exc:
                return ToolResult(False, "", f"无法创建回滚备份，未执行文件操作：{exc}")
            if cancelled.is_set():
                return ToolResult(False, "", "已取消执行。")
            if isinstance(tool, FileWriteTool):
                result = await tool.execute(call.arguments, working_dir, guard=guard)
            else:
                result = await tool.execute(call.arguments, working_dir)
            if result.success:
                if tool_changed_workspace(call.name, result):
                    await asyncio.to_thread(self.checkpoints.mark_mutated, captured)
                await asyncio.to_thread(self._update_snapshot_after_tool, call, working_dir, result)
            return result

        async with AsyncExitStack() as stack:
            # 多路径操作按相同顺序加锁，避免两个反向移动相互等待。
            for path in sorted(paths):
                lock = self._file_locks.setdefault(path, asyncio.Lock())
                await stack.enter_async_context(lock)
            task = asyncio.create_task(commit())
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled.set()
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not task.cancelled() and task.exception() is None and task.result().success:
                    raise _CancelledAfterCommit() from None
                raise

    async def execute(self, call: ToolCall, working_dir: str, role: str) -> ToolResult:
        tool = self.get(call.name)
        if tool is None:
            return ToolResult(False, "", f"Unknown tool: {call.name}")
        if call.parse_error:
            error = (
                f"{call.parse_error}。工具未执行。"
                "请缩短单次输出（如把大文件拆成多个小文件或分步编辑）后重试。"
            )
            ui.print_tool_result(call.name, False, error, role=role, call_id=call.id)
            return ToolResult(False, "", error)
        if not isinstance(call.arguments, dict):
            return ToolResult(False, "", "Tool arguments must be an object.")
        if self.plan_mode and call.name not in READ_ONLY_TOOLS:
            error = (
                f"当前处于只读规划模式 (/plan)，禁止执行 '{call.name}'。"
                "请仅使用只读工具调研并输出方案。"
            )
            ui.print_tool_result(call.name, False, error, role=role, call_id=call.id)
            return ToolResult(False, "", error)

        risk_level, _ = assess_tool_risk(call.name, call.arguments, working_dir)
        verified_argv: Optional[list[str]] = None
        if call.name == "run_command" and call.arguments.get("background") is not True:
            if risk_level == "readonly":
                verified_argv = resolve_readonly_command(
                    str(call.arguments.get("command") or ""), working_dir
                )
                # 执行前若无法再解析到受信任二进制，则取消只读免确认
                if verified_argv is None and not self.auto_approve:
                    risk_level = "standard"
        needs_approval = self._needs_approval(call.name, risk_level, call.arguments, working_dir)

        # 非交互模式下安全授权拒绝仍最优先
        if needs_approval and not self.interactive:
            error = (
                f"非交互模式禁止执行未获授权的工具 '{call.name}'（风险级别：{risk_level}）。"
                "工具未执行；如需在无人值守模式下允许，请显式传入 -y/--yes。"
            )
            ui.print_tool_result(call.name, False, error, role=role, call_id=call.id)
            return ToolResult(False, "", error)

        # 在弹出交互确认框前拦住未读盲改与过期快照，避免用户批准后才失败
        try:
            guard = await asyncio.to_thread(self._prepare_write, call, working_dir)
        except OSError as exc:
            precondition_error = str(exc)
            ui.print_tool_result(call.name, False, precondition_error, role=role, call_id=call.id)
            await asyncio.sleep(0)
            return ToolResult(False, "", precondition_error)

        # 锁仅保护终端交互确认阶段，已批准的工具可以并发执行
        if needs_approval:
            key = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False))
            async with self._approval_lock:
                # 二次检查：前一个并发请求可能刚被用户选了“a（本会话允许该工具/命令前缀）”
                if key not in self._denied and self._needs_approval(call.name, risk_level, call.arguments, working_dir):
                    decision = await ui.confirm_tool(role, call.name, call.arguments, working_dir)
                    if decision == "session":
                        if risk_level == "standard":
                            scope_key, _ = get_session_allow_scope(call.name, call.arguments, working_dir)
                            self._session_allowed_tools.add(scope_key)
                    elif decision is True or decision == "once":
                        pass
                    else:
                        self._denied.add(key)
                if key in self._denied:
                    ui.print_tool_result(call.name, False, f"已取消 {role} 的工具调用，未执行。", role=role, call_id=call.id)
                    return ToolResult(False, "", "Tool execution denied by user. Do not retry this action.")

        safety_snapshot: Optional[tuple[str, str]] = None
        if call.name == "run_command" and risk_level == "high":
            safety_snapshot = await asyncio.to_thread(create_git_safety_snapshot, working_dir)

        ui.print_tool_start(call.name, call.arguments, role=role, call_id=call.id)
        # 主动让出一次事件循环，使 WebSocket 发送协程立即把 tool_start 推向前端
        try:
            await asyncio.sleep(0)
            if call.name in MUTATING_TOOLS:
                result = await self._execute_mutation(tool, call, working_dir, guard)
            elif call.name == "read_file":
                from .file_tools import use_extra_read_dir

                with use_extra_read_dir(self._spill_dir):
                    result = await tool.execute(call.arguments, working_dir)
                if result.success:
                    await asyncio.to_thread(self._update_snapshot_after_tool, call, working_dir, result)
            elif call.name == "run_command" and verified_argv is not None:
                from .command_tools import RunCommandTool

                if isinstance(tool, RunCommandTool):
                    result = await tool.execute(
                        call.arguments, working_dir, verified_argv=verified_argv
                    )
                else:
                    result = await tool.execute(call.arguments, working_dir)
            else:
                result = await tool.execute(call.arguments, working_dir)
        except _CancelledAfterCommit:
            ui.print_tool_result(
                call.name, True, "取消时文件操作已完成，可通过 /undo 回滚。",
                role=role, call_id=call.id,
            )
            raise
        except asyncio.CancelledError:
            ui.print_tool_result(call.name, False, "已取消执行。", role=role, call_id=call.id)
            raise
        except Exception as exc:
            result = ToolResult(False, "", str(exc) or type(exc).__name__)
        if safety_snapshot is not None:
            ref_hash, ref_kind = safety_snapshot
            if not isinstance(result.metadata, dict):
                result.metadata = {}
            result.metadata["git_safety_ref"] = ref_hash
            result.metadata["git_safety_kind"] = ref_kind
            if ref_kind == "stash":
                recovery_note = (
                    f"[安全恢复点] 已记录高危命令执行前的 Git 快照 {ref_hash}"
                    f"（如需恢复跟踪文件改动：git checkout {ref_hash} -- .）"
                )
            else:
                recovery_note = (
                    f"[安全恢复点] 执行前 Git HEAD 为 {ref_hash}"
                    f"（如需回退：git reset --hard {ref_hash}）"
                )
            result.output = f"{result.output}\n{recovery_note}".strip() if result.output else recovery_note
        await asyncio.to_thread(self._spill_large_output, call.id, result)
        ui.print_tool_result(
            call.name,
            result.success,
            result.error or result.output,
            role=role,
            call_id=call.id,
        )
        await asyncio.sleep(0)
        return result
