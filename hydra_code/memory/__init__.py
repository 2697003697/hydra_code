"""
智能会话记忆管理。
实现滑动窗口、摘要压缩与关键决策提取。
"""

import hashlib
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

import tiktoken

_CL100K_CACHE_KEY = hashlib.sha1(
    b"https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
).hexdigest()
_encoder = None
_encoder_failed = False


def _has_local_cl100k_cache() -> bool:
    """仅当本地缓存已存在编码表时才初始化 tiktoken，避免离线环境联网阻塞启动。"""
    if "TIKTOKEN_CACHE_DIR" in os.environ:
        cache_dir = os.environ["TIKTOKEN_CACHE_DIR"]
    elif "DATA_GYM_CACHE_DIR" in os.environ:
        cache_dir = os.environ["DATA_GYM_CACHE_DIR"]
    else:
        cache_dir = os.path.join(tempfile.gettempdir(), "data-gym-cache")
    if not cache_dir:
        return False
    return os.path.isfile(os.path.join(cache_dir, _CL100K_CACHE_KEY))


def _get_encoder():
    """返回 tiktoken 编码器；若本地无缓存或加载失败则缓存失败状态并返回 None。"""
    global _encoder, _encoder_failed
    if _encoder is None and not _encoder_failed:
        if not _has_local_cl100k_cache():
            _encoder_failed = True
            return None
        try:
            _encoder = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _encoder_failed = True
    return _encoder


def count_tokens(text: str) -> int:
    if not text:
        return 0
    encoder = _get_encoder()
    if encoder is not None:
        try:
            try:
                return len(encoder.encode(text, disallowed_special=()))
            except TypeError:
                return len(encoder.encode(text))
        except Exception:
            pass
    return max(1, len(text) // 2)


class MessageType(Enum):
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    SYSTEM = "system"
    SUMMARY = "summary"


@dataclass
class MemoryMessage:
    role: MessageType
    content: str
    timestamp: str = ""
    token_count: int = 0
    importance: int = 0
    tool_calls: list = field(default_factory=list)
    tool_call_id: str = ""
    
    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = datetime.now().isoformat()
        if self.token_count == 0:
            self.token_count = self._estimate_tokens()
    
    def _estimate_tokens(self) -> int:
        parts = [self.content or ""]
        for tc in self.tool_calls or []:
            if isinstance(tc, dict):
                try:
                    parts.append(json.dumps(tc, ensure_ascii=False))
                except (TypeError, ValueError):
                    parts.append(str(tc))
            else:
                parts.append(str(getattr(tc, "name", "") or ""))
                try:
                    parts.append(json.dumps(getattr(tc, "arguments", None), ensure_ascii=False))
                except (TypeError, ValueError):
                    parts.append(str(tc))
        return count_tokens("\n".join(parts))


@dataclass
class KeyDecision:
    content: str
    timestamp: str


@dataclass
class ConversationMemory:
    max_messages: int = 30
    max_tokens: int = 8000

    messages: list[MemoryMessage] = field(default_factory=list)
    summaries: list[str] = field(default_factory=list)
    key_decisions: list[KeyDecision] = field(default_factory=list)
    files_created: list[str] = field(default_factory=list)
    files_modified: list[str] = field(default_factory=list)

    def __post_init__(self):
        self._lock = threading.Lock()
    
    def add_message(self, role: MessageType, content: str, importance: int = 0, **kwargs) -> MemoryMessage:
        msg = MemoryMessage(
            role=role,
            content=content,
            importance=importance,
            **kwargs
        )

        if importance == 0:
            if role == MessageType.USER:
                # 最新一条 USER 仍由 _message_groups 固定保留，历史旧 USER 允许随窗口压缩
                msg.importance = 5
            elif role == MessageType.TOOL:
                msg.importance = 3

        with self._lock:
            self.messages.append(msg)
            self._extract_key_info(content, role)
            self._maybe_compress()

        return msg
    
    def _extract_key_info(self, content: str, role: MessageType):
        # 文件变更只能由调用方依据真实工具结果确认，不能从回复文本猜测
        if role == MessageType.ASSISTANT:
            decision_patterns = [
                r'(?:决定|方案|解决|实现)[:：]\s*(.+)',
                r'(?:关键|重要|注意)[:：]\s*(.+)',
            ]
            
            for pattern in decision_patterns:
                matches = re.findall(pattern, content)
                for match in matches:
                    if len(match) > 10:
                        self.key_decisions.append(KeyDecision(
                            content=match[:200],
                            timestamp=datetime.now().isoformat(),
                        ))
    
    def _maybe_compress(self):
        total_tokens = sum(m.token_count for m in self.messages)

        if len(self.messages) > self.max_messages * 2 or total_tokens > self.max_tokens:
            self._compress_old_messages()

    def _message_groups(self, *, keep_pending=False):
        """按从新到旧的顺序产出 (消息组, 是否必须保留)，组内维持原有顺序。"""
        groups = []
        pending = set()
        for msg in self.messages:
            if msg.role == MessageType.TOOL:
                if msg.tool_call_id in pending:
                    groups[-1].append(msg)
                    pending.remove(msg.tool_call_id)
                continue

            if pending:  # 中间插入了其他消息，关闭未完成的工具调用轮次
                groups.pop()
                pending.clear()
            if msg.role == MessageType.ASSISTANT and msg.tool_calls:
                ids = {c.get("id") if isinstance(c, dict) else c.id for c in msg.tool_calls}
                if not all(ids) or len(ids) != len(msg.tool_calls):
                    continue
                pending = ids
            groups.append([msg])

        # 压缩可能在单个工具结果写入后、整轮尚未结束时触发
        if pending:
            unfinished = groups.pop()
            if keep_pending:
                yield unfinished, True

        # 即使超出预算，也固定保留最新的用户请求与最近完整的工具调用轮次
        latest = {MessageType.USER, MessageType.TOOL}
        for group in reversed(groups):
            role = group[-1].role
            required = role in latest or any(m.importance >= 8 for m in group)
            latest.discard(role)
            yield group, required

    def _compress_old_messages(self):
        keep_recent = max(5, self.max_messages // 2)
        kept, old_messages = [], []
        for group, required in self._message_groups(keep_pending=True):
            if required or len(kept) < keep_recent:
                kept.extend(reversed(group))
            else:
                old_messages.extend(reversed(group))

        self.messages = kept[::-1]
        summary = self._summarize_messages(old_messages[::-1])
        if summary:
            self.summaries.append(summary)
    
    def _summarize_messages(self, messages: list[MemoryMessage]) -> str:
        if not messages:
            return ""
        
        user_msgs = [m.content for m in messages if m.role == MessageType.USER]
        assistant_msgs = [m.content[:200] for m in messages if m.role == MessageType.ASSISTANT]
        
        parts = []
        
        if user_msgs:
            parts.append(f"用户请求: {user_msgs[-1][:100]}...")
        
        if assistant_msgs:
            parts.append(f"助手响应: {len(assistant_msgs)} 条")
        
        if self.files_created:
            parts.append(f"创建文件: {', '.join(self.files_created[-5:])}")
        
        if self.files_modified:
            parts.append(f"修改文件: {', '.join(self.files_modified[-5:])}")
        
        return " | ".join(parts) if parts else ""
    
    def get_context_for_model(self, max_tokens: int = 4000) -> list[dict]:
        result = []
        current_tokens = 0

        if self.summaries:
            summary_text = f"[历史摘要] {self.summaries[-1]}"
            result.append({"role": "system", "content": summary_text})
            current_tokens += count_tokens(summary_text)

        if self.key_decisions:
            decisions_text = "[关键决策]\n" + "\n".join([
                f"- {d.content[:100]}" for d in self.key_decisions[-3:]
            ])
            result.append({"role": "system", "content": decisions_text})
            current_tokens += count_tokens(decisions_text)

        files_context = []
        if self.files_created:
            files_context.append(f"已创建: {', '.join(self.files_created[-5:])}")
        if self.files_modified:
            files_context.append(f"已修改: {', '.join(self.files_modified[-5:])}")

        if files_context:
            text = "[文件操作] " + " | ".join(files_context)
            result.append({"role": "system", "content": text})
            current_tokens += count_tokens(text)

        remaining_budget = max_tokens - current_tokens

        role_map = {
            MessageType.USER: "user",
            MessageType.ASSISTANT: "assistant",
            MessageType.TOOL: "tool",
            MessageType.SYSTEM: "system",
        }

        selected = []
        for group, required in self._message_groups():
            cost = sum(m.token_count for m in group)
            if required or cost <= remaining_budget:
                selected.append(group)
                remaining_budget -= cost

        for group in reversed(selected):
            result.extend(self._msg_to_dict(msg, role_map) for msg in group)
        return result

    def _msg_to_dict(self, msg: MemoryMessage, role_map: dict) -> dict:
        msg_dict = {
            "role": role_map.get(msg.role, "user"),
            "content": msg.content,
        }
        if msg.tool_calls:
            msg_dict["tool_calls"] = msg.tool_calls
        if msg.tool_call_id:
            msg_dict["tool_call_id"] = msg.tool_call_id
        return msg_dict
    
    def get_compact_history(self) -> str:
        lines = []
        
        if self.summaries:
            lines.append(f"## 历史摘要\n{self.summaries[-1]}")
        
        if self.key_decisions:
            lines.append("\n## 关键决策")
            for d in self.key_decisions[-5:]:
                lines.append(f"- {d.content[:100]}")
        
        if self.files_created or self.files_modified:
            lines.append("\n## 文件操作")
            if self.files_created:
                lines.append(f"创建: {', '.join(self.files_created)}")
            if self.files_modified:
                lines.append(f"修改: {', '.join(self.files_modified)}")
        
        recent = self.messages[-5:]
        if recent:
            lines.append("\n## 最近对话")
            for msg in recent:
                role_name = {
                    MessageType.USER: "用户",
                    MessageType.ASSISTANT: "助手",
                    MessageType.TOOL: "工具",
                }.get(msg.role, "未知")
                lines.append(f"{role_name}: {msg.content[:100]}...")
        
        return "\n".join(lines)
    
    def clear(self):
        self.messages.clear()
        self.summaries.clear()
        self.key_decisions.clear()
        self.files_created.clear()
        self.files_modified.clear()
    
    def get_stats(self) -> dict:
        return {
            "message_count": len(self.messages),
            "total_tokens": sum(m.token_count for m in self.messages),
            "summary_count": len(self.summaries),
            "key_decisions": len(self.key_decisions),
            "files_created": len(self.files_created),
            "files_modified": len(self.files_modified),
        }
