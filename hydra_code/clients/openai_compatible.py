"""
OpenAI兼容API客户端。
支持StepFun、Qwen、DeepSeek、GLM等OpenAI兼容API。
"""

import json
from typing import Any, Callable, Optional

import httpx
from openai import AsyncOpenAI, AsyncAzureOpenAI

from .base import BaseClient, Message, Role, ToolCall, ToolDefinition


class OpenAICompatibleClient(BaseClient):
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model_name: str,
        enable_reasoning: bool = True,
        provider: str = "openai",
    ):
        self.base_url = base_url
        self.model_name = model_name
        self.enable_reasoning = enable_reasoning
        self.provider = provider.lower()
        
        if self.provider == "azure":
             self._client = AsyncAzureOpenAI(
                api_key=api_key,
                azure_endpoint=base_url,
                api_version="2024-05-01-preview",
                http_client=httpx.AsyncClient(timeout=120.0),
            )
        else:
            self._client = AsyncOpenAI(
                api_key=api_key,
                base_url=base_url,
                http_client=httpx.AsyncClient(timeout=120.0),
            )

    def _convert_messages(self, messages: list[Message]) -> list[dict[str, Any]]:
        result = []
        for msg in messages:
            if msg.role == Role.TOOL:
                result.append({
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id or "",
                    "content": msg.content or "",
                })
            else:
                result.append(msg.to_dict())
        return result

    def _convert_tools(self, tools: Optional[list[ToolDefinition]]) -> Optional[list[dict[str, Any]]]:
        if not tools:
            return None
        return [tool.to_dict() for tool in tools]

    @staticmethod
    def _unique_call_id(raw_id: Any, idx: int, seen: set[str]) -> str:
        """Guarantee non-empty, unique tool call IDs within a single assistant message."""
        base = str(raw_id).strip() if raw_id else f"call_{idx}"
        call_id = base
        suffix = idx
        while call_id in seen:
            call_id = f"{base}_{suffix}"
            suffix += 1
        seen.add(call_id)
        return call_id

    def _parse_tool_calls(self, tool_calls_data: list[Any]) -> list[ToolCall]:
        result = []
        seen_ids: set[str] = set()
        for idx, tc in enumerate(tool_calls_data):
            args, parse_error = self._parse_arguments(tc.function.arguments)
            result.append(ToolCall(
                id=self._unique_call_id(tc.id, idx, seen_ids),
                name=tc.function.name,
                arguments=args,
                parse_error=parse_error,
            ))
        return result

    @staticmethod
    def _parse_arguments(raw: Any) -> tuple[dict[str, Any], Optional[str]]:
        """Parse tool arguments; return (args, error). A bad payload never executes."""
        if isinstance(raw, dict):
            return raw, None
        text = raw or ""
        if not isinstance(text, str):
            text = str(text)
        if not text.strip():
            return {}, None
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, dict):
            return {}, (
                f"工具参数不是合法 JSON 对象（已接收 {len(text)} 字符，"
                "可能因 max_tokens 不足被截断）"
            )
        return parsed, None

    async def chat(
        self,
        messages: list[Message],
        tools: Optional[list[ToolDefinition]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
    ) -> Message:
        converted_messages = self._convert_messages(messages)
        converted_tools = self._convert_tools(tools)

        kwargs: dict[str, Any] = {
            "model": self.model_name,
            "messages": converted_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }

        if converted_tools:
            kwargs["tools"] = converted_tools
        
        if self.enable_reasoning:
            # DeepSeek specific handling
            if self.provider == "deepseek" or "api.deepseek.com" in self.base_url.lower():
                 kwargs["reasoning_effort"] = "high"
            # Generic thinking enabling (if supported by provider via extra_body)
            else:
                kwargs["extra_body"] = {
                    "enable_thinking": True,
                }

        try:
            response = await self._client.chat.completions.create(**kwargs)
        except Exception as e:
            error_msg = str(e)
            raise Exception(error_msg) from None

        if not response.choices:
            return Message(role=Role.ASSISTANT, content=None)

        choice = response.choices[0]
        content = choice.message.content
        tool_calls = None

        if choice.message.tool_calls:
            tool_calls = self._parse_tool_calls(choice.message.tool_calls)
        
        reasoning_content = None
        if hasattr(choice.message, "reasoning_content"):
            reasoning_content = choice.message.reasoning_content

        return Message(
            role=Role.ASSISTANT,
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls or [],
        )

    async def chat_stream(
        self,
        messages: list[Message],
        tools: Optional[list[ToolDefinition]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
        on_content: Optional[Callable[[str], None]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
        on_tool_update: Optional[Callable[[str, str], None]] = None,
    ) -> Message:
        converted_messages = self._convert_messages(messages)
        converted_tools = self._convert_tools(tools)

        kwargs: dict[str, Any] = {
            "model": self.model_name,
            "messages": converted_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
        }

        if converted_tools:
            kwargs["tools"] = converted_tools
        
        # DeepSeek reasoning effort handling
        if self.enable_reasoning and (self.provider == "deepseek" or "api.deepseek.com" in self.base_url.lower()):
             kwargs["reasoning_effort"] = "high"

        try:
            stream = await self._client.chat.completions.create(**kwargs)
        except Exception as e:
            error_msg = str(e)
            raise Exception(error_msg) from None

        content_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_calls_map: dict[int, dict[str, Any]] = {}

        async for chunk in stream:
            if not chunk.choices:
                continue

            delta = chunk.choices[0].delta

            if hasattr(delta, 'reasoning_content') and delta.reasoning_content:
                if on_thinking:
                    on_thinking(delta.reasoning_content)
                thinking_parts.append(delta.reasoning_content)

            if delta.content:
                if on_content:
                    on_content(delta.content)
                content_parts.append(delta.content)

            if delta.tool_calls:
                for tc in delta.tool_calls:
                    if tc.index is not None:
                        idx = int(tc.index)
                    elif tc.id and not any(v["id"] == tc.id for v in tool_calls_map.values()):
                        idx = len(tool_calls_map)
                    else:
                        idx = max(tool_calls_map.keys(), default=0)
                    if idx not in tool_calls_map:
                        tool_calls_map[idx] = {
                            "id": "",
                            "name": "",
                            "arguments": "",
                        }
                    
                    current_tool = tool_calls_map[idx]
                    
                    if tc.id:
                        current_tool["id"] = tc.id
                    
                    if tc.function:
                        if tc.function.name:
                            current_tool["name"] = tc.function.name
                        
                        if tc.function.arguments:
                            current_tool["arguments"] += tc.function.arguments
                            if on_tool_update:
                                # 传递当前工具名称和参数片段
                                on_tool_update(current_tool["name"], tc.function.arguments)

        content = "".join(content_parts) or None
        reasoning_content = "".join(thinking_parts) or None
        tool_calls = []
        
        # 从 map 中构建最终的 tool_calls 列表
        if tool_calls_map:
            seen_ids: set[str] = set()
            for idx in sorted(tool_calls_map.keys()):
                tc_data = tool_calls_map[idx]
                args, parse_error = self._parse_arguments(tc_data["arguments"])
                
                tool_calls.append(ToolCall(
                    id=self._unique_call_id(tc_data["id"], idx, seen_ids),
                    name=tc_data["name"],
                    arguments=args,
                    parse_error=parse_error,
                ))

        return Message(
            role=Role.ASSISTANT,
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
        )

    def supports_tools(self) -> bool:
        return True


def create_client(
    api_key: str,
    base_url: str,
    model_name: str,
    enable_reasoning: bool = True,
    provider: str = "openai",
) -> BaseClient:
    return OpenAICompatibleClient(
        api_key=api_key,
        base_url=base_url,
        model_name=model_name,
        enable_reasoning=enable_reasoning,
        provider=provider,
    )
