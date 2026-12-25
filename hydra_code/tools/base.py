"""工具基类、风险分级评估与会话级统一执行门禁。"""

import asyncio
import hashlib
import json
import re
import shlex
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..clients.base import Message, Role, ToolCall, ToolDefinition
from ..ui import ui
from .checkpoints import CheckpointManager

# 本地只读工具默认免确认（fetch_url 会访问外网，仍需用户确认）
READ_ONLY_TOOLS = frozenset({
    "read_file",
    "list_directory",
    "search_files",
    "search_code",
    "get_file_info",
})

_HIGH_RISK_COMMAND_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:^|[;&|]\s*)rm\s+(?:-[a-zA-Z]*[rR][a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*[rR]|-[a-zA-Z]*[rR]|--recursive)\b"), "递归或强制删除文件/目录"),
    (re.compile(r"(?:^|[;&|]\s*)(?:rmdir|rd)\s+.*(?:/s\b|/q\b)", re.IGNORECASE), "递归删除目录"),
    (re.compile(r"(?:^|[;&|]\s*)(?:del|erase)\s+.*(?:/s\b|/f\b|/q\b)", re.IGNORECASE), "批量/强制删除文件"),
    (re.compile(r"\bremove-item\b.*-recurse\b", re.IGNORECASE), "PowerShell 递归删除"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE), "丢弃未提交修改（git reset --hard）"),
    (re.compile(r"\bgit\s+clean\s+-[a-zA-Z]*f", re.IGNORECASE), "强制清理未跟踪文件（git clean -f）"),
    (re.compile(r"\bgit\s+push\s+(?:.*?\s)?(?:--force(?:-with-lease)?|-f)\b", re.IGNORECASE), "强制推送远程分支（git push --force）"),
    (re.compile(r"\bgit\s+checkout\s+--\s+\.", re.IGNORECASE), "覆盖工作区全部未提交改动"),
    (re.compile(r"\bgit\s+branch\s+-D\b"), "强制删除 Git 分支"),
    (re.compile(r"(?:^|[;&|]\s*)(?:mkfs(?:\.\w+)?|format\s+[a-zA-Z]:|dd\s+if=)", re.IGNORECASE), "磁盘/文件系统底层写入"),
    (re.compile(r"(?:^|[;&|]\s*)(?:shutdown|reboot)\b", re.IGNORECASE), "关机或重启系统"),
    (re.compile(r"\b(?:drop\s+(?:table|database)|truncate\s+table)\b", re.IGNORECASE), "破坏性数据库操作"),
    (re.compile(r"(?:curl|wget|iwr|invoke-webrequest)\b.*\|\s*(?:sh|bash|zsh|pwsh|powershell|iex)\b", re.IGNORECASE), "管道执行远程脚本"),
    (re.compile(r"\bchmod\s+-R\s+777\b|\bchown\s+-R\b", re.IGNORECASE), "递归修改系统权限/属主"),
)


_SHELL_META_RE = re.compile(r"[|&;><`\n\r]|\$\(")
_SIMPLE_READONLY_CMDS = frozenset({
    "pwd", "ls", "dir", "whoami", "hostname", "which", "where", "tree", "uname", "id",
})
_GIT_READONLY_SUBCMDS = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files"})
_GIT_FORBIDDEN_FLAGS = frozenset({"-o", "--output", "--ext-diff"})
_GIT_BRANCH_READONLY_FLAGS = frozenset({
    "-a", "-r", "-v", "-vv", "--all", "--remotes", "--list", "--show-current",
})
_GIT_TAG_READONLY_FLAGS = frozenset({"-l", "--list"})
_GIT_REMOTE_READONLY_FLAGS = frozenset({"-v", "--verbose"})
_VERSION_QUERY_PAIRS = frozenset({
    ("python", "-v"), ("python", "--version"),
    ("python3", "-v"), ("python3", "--version"),
    ("py", "-v"), ("py", "--version"),
    ("node", "-v"), ("node", "--version"),
    ("npm", "-v"), ("npm", "--version"),
    ("git", "--version"),
    ("pytest", "--version"),
    ("go", "version"),
    ("cargo", "--version"),
})
_SUBCOMMAND_PREFIX_TOOLS = frozenset({
    "git", "npm", "pnpm", "yarn", "cargo", "go", "docker", "kubectl", "pip", "uv", "poetry",
})
_MAX_FINGERPRINT_BYTES = 2_000_000


def _split_command(cmd: str) -> Optional[list[str]]:
    try:
        tokens = shlex.split(cmd, posix=(sys.platform != "win32"))
        return tokens if tokens else None
    except ValueError:
        parts = cmd.split()
        return parts if parts else None


def _normalize_exe_name(raw: str) -> str:
    name = raw.strip().strip('"').strip("'").replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def is_readonly_command(cmd: str) -> bool:
    """判断终端命令是否为无副作用的纯只读查询命令。"""
    text = (cmd or "").strip()
    if not text or _SHELL_META_RE.search(text):
        return False
    for regex, _ in _HIGH_RISK_COMMAND_PATTERNS:
        if regex.search(text):
            return False

    tokens = _split_command(text)
    if not tokens:
        return False
    exe = _normalize_exe_name(tokens[0])

    if exe in _SIMPLE_READONLY_CMDS:
        return True

    if len(tokens) == 2:
        second = tokens[1].lower()
        if (exe, second) in _VERSION_QUERY_PAIRS:
            # 区分 python -V（大写查看版本）与 python -v（交互式 verbose 启动解释器）
            if exe in ("python", "python3", "py") and tokens[1] == "-v":
                return False
            return True

    if exe == "git" and len(tokens) >= 2:
        sub = tokens[1].lower()
        rest = tokens[2:]
        if sub in _GIT_READONLY_SUBCMDS:
            for tok in rest:
                low = tok.lower()
                if low in _GIT_FORBIDDEN_FLAGS or low.startswith("--output="):
                    return False
            return True
        if sub == "branch":
            return all(tok.lower() in _GIT_BRANCH_READONLY_FLAGS for tok in rest)
        if sub == "tag":
            return all(tok.lower() in _GIT_TAG_READONLY_FLAGS for tok in rest)
        if sub == "remote":
            return all(tok.lower() in _GIT_REMOTE_READONLY_FLAGS for tok in rest)

    return False


def extract_command_prefix(cmd: str) -> str:
    """提取用于会话级放行的安全命令前缀（含复杂 shell 语法时返回空串）。"""
    text = (cmd or "").strip()
    if not text or _SHELL_META_RE.search(text):
        return ""
    tokens = _split_command(text)
    if not tokens:
        return ""
    exe = _normalize_exe_name(tokens[0])
    if not exe:
        return ""
    if exe in ("python", "python3", "py") and len(tokens) >= 3 and tokens[1] == "-m":
        return f"{exe} -m {tokens[2]}"
    if exe in _SUBCOMMAND_PREFIX_TOOLS and len(tokens) >= 2 and not tokens[1].startswith("-"):
        return f"{exe} {tokens[1].lower()}"
    return exe


def get_session_allow_scope(name: str, args: dict[str, Any]) -> tuple[str, str]:
    """返回 `(会话授权键, 面向用户的授权范围说明)`。"""
    if name != "run_command":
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
        if st.st_size > _MAX_FINGERPRINT_BYTES:
            return None
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return (st.st_mtime_ns, st.st_size, digest)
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
        for regex, reason in _HIGH_RISK_COMMAND_PATTERNS:
            if regex.search(cmd):
                return "high", reason
        if is_readonly_command(cmd):
            return "readonly", ""

    return "standard", ""


@dataclass
class ToolResult:
    success: bool
    output: str
    error: Optional[str] = None

    def to_message(self, call_id: str) -> Message:
        content = self.output if self.success else f"Error: {self.error or self.output}"
        if len(content) > 8000:
            content = content[:8000] + "\n... [内容已截断]"
        return Message(role=Role.TOOL, content=content, tool_call_id=call_id)


class Tool(ABC):
    name: str
    description: str

    @abstractmethod
    def get_definition(self) -> ToolDefinition:
        pass

    @abstractmethod
    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        pass


class ToolRegistry:
    def __init__(self, *, auto_approve: bool = False, auto_approve_readonly: bool = True):
        self._tools: dict[str, Tool] = {}
        self.auto_approve = auto_approve is True
        self.auto_approve_readonly = auto_approve_readonly is True
        self._approval_lock = asyncio.Lock()
        self._denied: set[tuple[str, str]] = set()
        self._session_allowed_tools: set[str] = set()
        self.plan_mode: bool = False
        self._read_snapshots: dict[str, tuple[int, int, str]] = {}
        self.checkpoints = CheckpointManager()

    def register(self, tool: Tool) -> None:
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
        self.checkpoints.begin_turn(label)

    def _needs_approval(
        self,
        tool_name: str,
        risk_level: str,
        args: Optional[dict[str, Any]] = None,
    ) -> bool:
        if self.auto_approve is True:
            return False
        if risk_level == "readonly" and self.auto_approve_readonly:
            return False
        # 高危操作绝不允许通过本会话“记住常规工具/命令前缀”跳过确认
        if risk_level == "standard":
            scope_key, _ = get_session_allow_scope(tool_name, args or {})
            if scope_key in self._session_allowed_tools or tool_name in self._session_allowed_tools:
                return False
        return True

    def _check_stale_file(self, call: ToolCall, working_dir: str) -> Optional[str]:
        """校验目标文件自上次 read_file 后是否已被外部改动。"""
        if call.name not in ("edit_file", "write_file"):
            return None
        target_arg, resolved = _resolve_target_path(call.arguments, working_dir)
        if resolved is None or not resolved.exists() or not resolved.is_file():
            return None
        key = str(resolved)
        saved = self._read_snapshots.get(key)
        if saved is None:
            return None
        try:
            st = resolved.stat()
            if st.st_mtime_ns == saved[0] and st.st_size == saved[1]:
                return None
        except OSError:
            return None
        current = _compute_file_fingerprint(resolved)
        if current is None or current[2] != saved[2]:
            return (
                f"文件 '{target_arg}' 自上次 read_file 后已被外部或其他任务修改，已拒绝盲写。"
                "请先重新调用 read_file 查看最新内容后再修改。"
            )
        self._read_snapshots[key] = current
        return None

    def _update_snapshot_after_tool(self, call: ToolCall, working_dir: str) -> None:
        _, resolved = _resolve_target_path(call.arguments, working_dir)
        if resolved is None:
            return
        key = str(resolved)
        if call.name in ("read_file", "write_file", "edit_file"):
            fp = _compute_file_fingerprint(resolved)
            if fp is not None:
                self._read_snapshots[key] = fp
        elif call.name in ("delete_file", "move_file"):
            self._read_snapshots.pop(key, None)

    async def execute(self, call: ToolCall, working_dir: str, role: str) -> ToolResult:
        tool = self.get(call.name)
        if tool is None:
            return ToolResult(False, "", f"Unknown tool: {call.name}")
        if call.parse_error:
            error = (
                f"{call.parse_error}。工具未执行。"
                "请缩短单次输出（如把大文件拆成多个小文件或分步编辑）后重试。"
            )
            ui.print_tool_result(call.name, False, error, role=role)
            return ToolResult(False, "", error)
        if not isinstance(call.arguments, dict):
            return ToolResult(False, "", "Tool arguments must be an object.")
        if self.plan_mode and call.name not in READ_ONLY_TOOLS:
            error = (
                f"当前处于只读规划模式 (/plan)，禁止执行 '{call.name}'。"
                "请仅使用只读工具调研并输出方案。"
            )
            ui.print_tool_result(call.name, False, error, role=role)
            return ToolResult(False, "", error)

        risk_level, _ = assess_tool_risk(call.name, call.arguments, working_dir)

        # 锁仅保护终端交互确认阶段，已批准的工具可以并发执行
        if self._needs_approval(call.name, risk_level, call.arguments):
            key = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False))
            async with self._approval_lock:
                # 二次检查：前一个并发请求可能刚被用户选了“a（本会话允许该工具/命令前缀）”
                if key not in self._denied and self._needs_approval(call.name, risk_level, call.arguments):
                    decision = await ui.confirm_tool(role, call.name, call.arguments, working_dir)
                    if decision == "session":
                        if risk_level == "standard":
                            scope_key, _ = get_session_allow_scope(call.name, call.arguments)
                            self._session_allowed_tools.add(scope_key)
                    elif decision is True or decision == "once":
                        pass
                    else:
                        self._denied.add(key)
                if key in self._denied:
                    ui.print_tool_result(call.name, False, f"已取消 {role} 的工具调用，未执行。", role=role)
                    return ToolResult(False, "", "Tool execution denied by user. Do not retry this action.")

        stale_error = self._check_stale_file(call, working_dir)
        if stale_error:
            ui.print_tool_result(call.name, False, stale_error, role=role)
            return ToolResult(False, "", stale_error)

        captured_paths = self.checkpoints.capture_before(call.name, call.arguments, working_dir)
        ui.print_tool_start(call.name, call.arguments, role=role)
        try:
            result = await tool.execute(call.arguments, working_dir)
        except Exception as exc:
            result = ToolResult(False, "", str(exc) or type(exc).__name__)
        if result.success:
            if captured_paths:
                self.checkpoints.mark_mutated(captured_paths)
            self._update_snapshot_after_tool(call, working_dir)
        ui.print_tool_result(call.name, result.success, result.error or result.output, role=role)
        return result
