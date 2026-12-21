"""
面向不同模型服务商的 API 客户端封装。
所有服务商均通过 OpenAI 兼容接口协议调用。
"""

from .base import BaseClient, Message, Role, TokenUsage, ToolCall, ToolDefinition
from .openai_compatible import OpenAICompatibleClient, create_client

__all__ = ["BaseClient", "Message", "Role", "TokenUsage", "ToolCall", "ToolDefinition", "OpenAICompatibleClient", "create_client"]
