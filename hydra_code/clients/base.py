"""
基础客户端接口与数据结构。
"""

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional


class Role(Enum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    parse_error: Optional[str] = None


@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    estimated: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class Message:
    role: Role
    content: Optional[str] = None
    reasoning_content: Optional[str] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: Optional[str] = None
    usage: Optional[TokenUsage] = None
    tool_success: Optional[bool] = None  # 仅用于本地会话持久化与前端投影，不发往上游模型
    # 本轮返回的行区间、文件版本和任务状态，只供本地编排使用，不写入会话或模型请求。
    tool_metadata: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"role": self.role.value}

        if self.content:
            result["content"] = self.content
        elif not (self.role == Role.ASSISTANT and self.tool_calls):
            result["content"] = ""
            
        if self.reasoning_content:
            result["reasoning_content"] = self.reasoning_content

        if self.tool_calls:
            result["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": (
                            json.dumps(tc.arguments, ensure_ascii=False)
                            if isinstance(tc.arguments, dict)
                            else str(tc.arguments or "{}")
                        ),
                    },
                }
                for tc in self.tool_calls
            ]

        if self.role == Role.TOOL and self.tool_call_id:
            result["tool_call_id"] = self.tool_call_id

        return result


@dataclass
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class BaseClient(ABC):
    @abstractmethod
    async def chat(
        self,
        messages: list[Message],
        tools: Optional[list[ToolDefinition]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
    ) -> Message:
        pass

    @abstractmethod
    async def chat_stream(
        self,
        messages: list[Message],
        tools: Optional[list[ToolDefinition]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
        on_content: Optional[Callable[[str], None]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
        on_tool_update: Optional[Callable[[str, str], None]] = None,  # (tool_name, json_chunk)
    ) -> Message:
        pass

    @abstractmethod
    def supports_tools(self) -> bool:
        pass

    async def aclose(self) -> None:
        """关闭底层网络资源（默认空实现，供子类覆盖）。"""
        return None
