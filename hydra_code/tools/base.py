"""Base tool interface and session-scoped execution gate."""

import asyncio
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

from ..clients.base import Message, Role, ToolCall, ToolDefinition
from ..ui import ui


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
    def __init__(self, *, auto_approve: bool = False):
        self._tools: dict[str, Tool] = {}
        self.auto_approve = auto_approve is True
        self._approval_lock = asyncio.Lock()
        self._denied: set[tuple[str, str]] = set()

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def get_all_definitions(self) -> list[ToolDefinition]:
        return [tool.get_definition() for tool in self._tools.values()]

    def list_tools(self) -> list[str]:
        return list(self._tools.keys())

    def begin_turn(self) -> None:
        self._denied.clear()

    async def execute(self, call: ToolCall, working_dir: str, role: str) -> ToolResult:
        tool = self.get(call.name)
        if tool is None:
            return ToolResult(False, "", f"Unknown tool: {call.name}")
        if call.parse_error:
            error = (
                f"{call.parse_error}。工具未执行。"
                "请缩短单次输出（如把大文件拆成多个小文件或分步编辑）后重试。"
            )
            ui.print_tool_result(call.name, False, error)
            return ToolResult(False, "", error)
        if not isinstance(call.arguments, dict):
            return ToolResult(False, "", "Tool arguments must be an object.")

        # The lock protects only terminal input. Approved tools can run concurrently.
        if self.auto_approve is not True:
            key = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False))
            async with self._approval_lock:
                if key not in self._denied:
                    approved = await ui.confirm_tool(role, call.name, call.arguments, working_dir)
                    if not approved:
                        self._denied.add(key)
                if key in self._denied:
                    ui.print_tool_result(call.name, False, f"已取消 {role} 的工具调用，未执行。")
                    return ToolResult(False, "", "Tool execution denied by user. Do not retry this action.")

        ui.print_tool_start(call.name, call.arguments)
        try:
            result = await tool.execute(call.arguments, working_dir)
        except Exception as exc:
            result = ToolResult(False, "", str(exc) or type(exc).__name__)
        ui.print_tool_result(call.name, result.success, result.error or result.output)
        return result
