"""工具基类、风险分级评估与会话级统一执行门禁。"""

import asyncio
import hashlib
import json
import re
import shlex
import shutil
import sys
import tempfile
import threading
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..clients.base import Message, Role, ToolCall, ToolDefinition
from ..todo import TaskStatus
from ..ui import ui
from .checkpoints import CheckpointManager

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

_HIGH_RISK_COMMAND_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:^|[;&|]\s*)rm\s+(?:-[a-zA-Z]*[rR][a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*[rR]|-[a-zA-Z]*[rR]|--recursive)\b"), "递归或强制删除文件/目录"),
    (re.compile(r"(?:^|[;&|]\s*)(?:rmdir|rd)\s+.*(?:/s\b|/q\b)", re.IGNORECASE), "递归删除目录"),
    (re.compile(r"(?:^|[;&|]\s*)(?:del|erase)\s+.*(?:/s\b|/f\b|/q\b)", re.IGNORECASE), "批量/强制删除文件"),
    (re.compile(r"\bremove-item\b.*-recurse\b", re.IGNORECASE), "PowerShell 递归删除"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE), "丢弃未提交修改（git reset --hard）"),
    (re.compile(r"\bgit\s+clean\b.*(?:--force\b|-[a-zA-Z]*f)", re.IGNORECASE), "强制清理未跟踪文件（git clean -f/--force）"),
    (re.compile(r"\bfind\b.*\s(?:-delete\b|-exec(?:dir)?\s+(?:rm|unlink|rmdir)\b)", re.IGNORECASE), "递归查找并删除文件（find -delete/-exec rm）"),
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
_WRAPPER_EXES = frozenset({
    "sudo", "doas", "runas", "su", "env", "command", "nohup", "time", "nice", "timeout",
})
_GIT_OPTS_WITH_ARG = frozenset({
    "-c", "-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--exec-path",
})
_SENSITIVE_FILENAMES = frozenset({
    ".env", ".hydra-code", ".netrc", ".npmrc", ".pypirc",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials.json",
})
_SENSITIVE_SAFE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_SENSITIVE_EXTS = frozenset({".pem", ".key", ".p12", ".pfx"})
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


def _strip_command_wrappers(tokens: list[str]) -> tuple[list[str], bool]:
    """剥离外层包装命令（sudo/env/timeout 等）以便准确识别真实危险命令。"""
    idx = 0
    wrapped = False
    n = len(tokens)
    while idx < n:
        exe = _normalize_exe_name(tokens[idx])
        if exe not in _WRAPPER_EXES:
            break
        wrapped = True
        idx += 1
        if exe == "env":
            while idx < n and (tokens[idx].startswith("-") or ("=" in tokens[idx] and not tokens[idx].startswith("="))):
                if tokens[idx] in ("-u", "--unset", "-C", "--chdir") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
        elif exe in ("sudo", "doas"):
            while idx < n and tokens[idx].startswith("-"):
                opt = tokens[idx]
                if opt in ("-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
        elif exe == "timeout":
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] in ("-s", "--signal", "-k", "--kill-after") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            if idx < n:
                idx += 1
        elif exe == "nice":
            if idx < n and tokens[idx] in ("-n", "--adjustment") and idx + 1 < n:
                idx += 2
            elif idx < n and tokens[idx].startswith("-"):
                idx += 1
        elif exe == "command":
            while idx < n and tokens[idx].startswith("-"):
                idx += 1
    return tokens[idx:], wrapped


def _extract_git_subcommand(tokens: list[str]) -> tuple[Optional[str], list[str], bool]:
    """跳过 git 全局选项并返回 `(子命令, 剩余参数, 是否出现全局选项)`。"""
    idx = 1
    saw_global = False
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok in _GIT_OPTS_WITH_ARG:
            saw_global = True
            idx += 2
            continue
        if tok.startswith(("-C", "-c")) and len(tok) > 2:
            saw_global = True
            idx += 1
            continue
        if tok.startswith("--") and "=" in tok:
            saw_global = True
            idx += 1
            continue
        if tok.startswith("-"):
            saw_global = True
            idx += 1
            continue
        return tok.lower(), tokens[idx + 1:], saw_global
    return None, [], saw_global


def _is_sensitive_file_path(raw_path: str) -> bool:
    """识别疑似含 API 密钥、私钥或凭据的敏感文件。"""
    if not raw_path or not isinstance(raw_path, str):
        return False
    name = raw_path.replace("\\", "/").rsplit("/", 1)[-1].lower()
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


def _detect_high_risk_tokens(tokens: list[str]) -> Optional[str]:
    if not tokens:
        return None
    exe = _normalize_exe_name(tokens[0])
    if exe == "rm":
        for tok in tokens[1:]:
            if tok == "--":
                break
            if tok == "--recursive" or (tok.startswith("-") and not tok.startswith("--") and ("r" in tok[1:].lower())):
                return "递归或强制删除文件/目录"
    elif exe == "find":
        rest = tokens[1:]
        for i, tok in enumerate(rest):
            if tok == "-delete":
                return "递归查找并删除文件（find -delete）"
            if tok in ("-exec", "-execdir") and i + 1 < len(rest):
                target = _normalize_exe_name(rest[i + 1])
                if target in ("rm", "unlink", "rmdir"):
                    return "递归查找并删除文件（find -exec rm）"
    elif exe == "git":
        sub, rest, _ = _extract_git_subcommand(tokens)
        if sub == "reset" and "--hard" in rest:
            return "丢弃未提交修改（git reset --hard）"
        if sub == "clean":
            for tok in rest:
                if tok == "--force" or (tok.startswith("-") and not tok.startswith("--") and "f" in tok[1:]):
                    return "强制清理未跟踪文件（git clean -f/--force）"
        if sub == "push":
            for tok in rest:
                if tok in ("-f", "--force", "--force-with-lease") or tok.startswith("--force-with-lease="):
                    return "强制推送远程分支（git push --force）"
        if sub == "branch" and "-D" in rest:
            return "强制删除 Git 分支"
        if sub == "checkout" and "--" in rest and "." in rest[rest.index("--") + 1:]:
            return "覆盖工作区全部未提交改动"
    return None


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
    """提取用于会话级放行的安全命令前缀（包装器、全局选项或复杂语法均退回精确命令）。"""
    text = (cmd or "").strip()
    if not text or _SHELL_META_RE.search(text):
        return ""
    tokens = _split_command(text)
    if not tokens:
        return ""
    _, has_wrapper = _strip_command_wrappers(tokens)
    if has_wrapper:
        return ""
    exe = _normalize_exe_name(tokens[0])
    if not exe:
        return ""
    if exe in ("python", "python3", "py") and len(tokens) >= 3 and tokens[1] == "-m":
        return f"{exe} -m {tokens[2]}"
    if exe == "git":
        sub, _, saw_global = _extract_git_subcommand(tokens)
        if saw_global or not sub:
            return ""
        return f"git {sub}"
    if exe in _SUBCOMMAND_PREFIX_TOOLS:
        if len(tokens) < 2 or tokens[1].startswith("-"):
            return ""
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
    if name == "read_file":
        target = args.get("file_path") or args.get("path") or ""
        if _is_sensitive_file_path(str(target)):
            return "standard", "读取疑似包含密钥或凭据的敏感文件"
        return "readonly", ""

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
        tokens = _split_command(cmd)
        if tokens:
            inner_tokens, has_wrapper = _strip_command_wrappers(tokens)
            inner_reason = _detect_high_risk_tokens(inner_tokens)
            if inner_reason:
                return "high", inner_reason
            if inner_tokens and has_wrapper:
                inner_cmd = " ".join(inner_tokens)
                for regex, reason in _HIGH_RISK_COMMAND_PATTERNS:
                    if regex.search(inner_cmd):
                        return "high", reason
                return "standard", ""
        if args.get("background") is True:
            return "standard", ""
        if is_readonly_command(cmd):
            return "readonly", ""

    return "standard", ""


@dataclass
class ToolResult:
    success: bool
    output: str
    error: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_message(self, call_id: str) -> Message:
        content = self.output if self.success else f"Error: {self.error or self.output}"
        if len(content) > MAX_TOOL_OUTPUT_CHARS:
            total_chars = len(content)
            total_lines = content.count("\n") + 1
            spill_path = self.metadata.get("spill_path") if isinstance(self.metadata, dict) else None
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
        )


class Tool(ABC):
    name: str
    description: str

    @abstractmethod
    def get_definition(self) -> ToolDefinition:
        pass

    @abstractmethod
    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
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
        self._denied: set[tuple[str, str]] = set()
        self._session_allowed_tools: set[str] = set()
        self._plan_mode: bool = False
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
        self._plan_mode = flag
        if flag:
            self._auto_approve = False
            self._auto_approve_edits = False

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
        """释放工具落盘目录与已登记的后台命令进程。"""
        self.cleanup_spill_dir()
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
        return risk_level == "readonly" and not self._needs_approval(call.name, risk_level, call.arguments)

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
    ) -> bool:
        if self.auto_approve is True:
            return False
        if risk_level == "readonly" and self.auto_approve_readonly:
            return False
        # 高危操作绝不允许通过本会话“记住常规工具/命令前缀”或自动模式跳过确认
        if risk_level == "standard":
            if self._auto_approve_edits and tool_name not in AUTO_CONFIRM_STANDARD_TOOLS:
                return False
            scope_key, _ = get_session_allow_scope(tool_name, args or {})
            if scope_key in self._session_allowed_tools or tool_name in self._session_allowed_tools:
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

    def _check_write_preconditions(self, call: ToolCall, working_dir: str) -> Optional[str]:
        """校验修改现有非空文件前是否已读取，以及自上次读取后是否被外部改动。"""
        if call.name not in ("edit_file", "write_file"):
            return None
        target_arg, resolved = _resolve_target_path(call.arguments, working_dir)
        if resolved is None or not resolved.exists() or not resolved.is_file():
            return None
        try:
            st = resolved.stat()
        except OSError:
            return None
        if st.st_size == 0:
            return None
        key = str(resolved)
        with self._state_lock:
            saved = self._read_snapshots.get(key)
        if saved is None:
            if self.enforce_read_before_write:
                return (
                    f"请先调用 read_file 读取现有文件 '{target_arg}' 核对当前内容后再执行 {call.name}，"
                    "避免凭印象盲改。"
                )
            return None
        if st.st_mtime_ns == saved[0] and st.st_size == saved[1]:
            return None
        current = _compute_file_fingerprint(resolved)
        if current is None or current[2] != saved[2]:
            return (
                f"文件 '{target_arg}' 自上次 read_file 后已被外部或其他任务修改，已拒绝盲写。"
                "请先重新调用 read_file 查看最新内容后再修改。"
            )
        with self._state_lock:
            self._read_snapshots[key] = current
        return None

    def _check_stale_file(self, call: ToolCall, working_dir: str) -> Optional[str]:
        return self._check_write_preconditions(call, working_dir)

    def _update_snapshot_after_tool(self, call: ToolCall, working_dir: str) -> None:
        _, resolved = _resolve_target_path(call.arguments, working_dir)
        if resolved is None:
            return
        key = str(resolved)
        if call.name in ("read_file", "write_file", "edit_file"):
            fp = _compute_file_fingerprint(resolved)
            if fp is not None:
                with self._state_lock:
                    self._read_snapshots[key] = fp
        elif call.name in ("delete_file", "move_file"):
            with self._state_lock:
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
        needs_approval = self._needs_approval(call.name, risk_level, call.arguments)

        # 非交互模式下安全授权拒绝仍最优先
        if needs_approval and not self.interactive:
            error = (
                f"非交互模式禁止执行未获授权的工具 '{call.name}'（风险级别：{risk_level}）。"
                "工具未执行；如需在无人值守模式下允许，请显式传入 -y/--yes。"
            )
            ui.print_tool_result(call.name, False, error, role=role, call_id=call.id)
            return ToolResult(False, "", error)

        # 在弹出交互确认框前拦住未读盲改与过期快照，避免用户批准后才失败
        precondition_error = await asyncio.to_thread(self._check_write_preconditions, call, working_dir)
        if precondition_error:
            ui.print_tool_result(call.name, False, precondition_error, role=role, call_id=call.id)
            await asyncio.sleep(0)
            return ToolResult(False, "", precondition_error)

        # 锁仅保护终端交互确认阶段，已批准的工具可以并发执行
        if needs_approval:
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
                    ui.print_tool_result(call.name, False, f"已取消 {role} 的工具调用，未执行。", role=role, call_id=call.id)
                    return ToolResult(False, "", "Tool execution denied by user. Do not retry this action.")

        captured_paths = await asyncio.to_thread(
            self.checkpoints.capture_before, call.name, call.arguments, working_dir
        )
        ui.print_tool_start(call.name, call.arguments, role=role, call_id=call.id)
        # 主动让出一次事件循环，使 WebSocket 发送协程立即把 tool_start 推向前端
        await asyncio.sleep(0)
        try:
            result = await tool.execute(call.arguments, working_dir)
        except asyncio.CancelledError:
            ui.print_tool_result(call.name, False, "已取消执行。", role=role, call_id=call.id)
            raise
        except Exception as exc:
            result = ToolResult(False, "", str(exc) or type(exc).__name__)
        if result.success:
            if captured_paths:
                await asyncio.to_thread(self.checkpoints.mark_mutated, captured_paths)
            await asyncio.to_thread(self._update_snapshot_after_tool, call, working_dir)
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
