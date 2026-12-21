"""工具基类、风险分级评估与会话级统一执行门禁。"""

import asyncio
import json
import re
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


def assess_tool_risk(name: str, args: dict[str, Any], working_dir: str) -> tuple[str, str]:
    """评估工具调用风险等级，返回 `(等级, 风险说明)`。

    等级取值：
    - `"readonly"`：纯本地只读工具；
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
        self.checkpoints = CheckpointManager()

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def get_all_definitions(self) -> list[ToolDefinition]:
        return [tool.get_definition() for tool in self._tools.values()]

    def list_tools(self) -> list[str]:
        return list(self._tools.keys())

    def begin_turn(self, label: str = "") -> None:
        self._denied.clear()
        self.checkpoints.begin_turn(label)

    def _needs_approval(self, tool_name: str, risk_level: str) -> bool:
        if self.auto_approve is True:
            return False
        if risk_level == "readonly" and self.auto_approve_readonly:
            return False
        # 高危操作绝不允许通过本会话“记住常规工具”跳过确认
        if risk_level == "standard" and tool_name in self._session_allowed_tools:
            return False
        return True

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

        risk_level, _ = assess_tool_risk(call.name, call.arguments, working_dir)

        # 锁仅保护终端交互确认阶段，已批准的工具可以并发执行
        if self._needs_approval(call.name, risk_level):
            key = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False))
            async with self._approval_lock:
                # 二次检查：前一个并发请求可能刚被用户选了“a（本会话允许）”
                if key not in self._denied and self._needs_approval(call.name, risk_level):
                    decision = await ui.confirm_tool(role, call.name, call.arguments, working_dir)
                    if decision == "session":
                        if risk_level == "standard":
                            self._session_allowed_tools.add(call.name)
                    elif decision is True or decision == "once":
                        pass
                    else:
                        self._denied.add(key)
                if key in self._denied:
                    ui.print_tool_result(call.name, False, f"已取消 {role} 的工具调用，未执行。", role=role)
                    return ToolResult(False, "", "Tool execution denied by user. Do not retry this action.")

        captured_paths = self.checkpoints.capture_before(call.name, call.arguments, working_dir)
        ui.print_tool_start(call.name, call.arguments, role=role)
        try:
            result = await tool.execute(call.arguments, working_dir)
        except Exception as exc:
            result = ToolResult(False, "", str(exc) or type(exc).__name__)
        if result.success and captured_paths:
            self.checkpoints.mark_mutated(captured_paths)
        ui.print_tool_result(call.name, result.success, result.error or result.output, role=role)
        return result
