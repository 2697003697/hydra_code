"""
轻量本地会话持久化模块。
将对话历史、模式、工作历史与记忆摘要保存到 `~/.hydra-code-sessions/`，支持 `/sessions` 与 `/resume`。
"""

import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .clients.base import Message, Role, TokenUsage, ToolCall
from .codebase.context import WorkHistory
from .memory import ConversationMemory, KeyDecision, MemoryMessage, MessageType

SESSIONS_DIR_NAME = ".hydra-code-sessions"
MAX_SAVED_SESSIONS = 30
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]")


def get_sessions_dir() -> Path:
    """动态返回会话存储目录路径（便于测试覆盖 Path.home）。"""
    return Path.home() / SESSIONS_DIR_NAME


def generate_session_id() -> str:
    """生成带时间戳的唯一会话 ID。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


def _sanitize_session_id(session_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("", (session_id or "").strip())
    return cleaned or generate_session_id()


def serialize_message(msg: Message) -> dict[str, Any]:
    """将 Message 对象序列化为 JSON 字典。"""
    data: dict[str, Any] = {
        "role": msg.role.value,
        "content": msg.content,
        "reasoning_content": msg.reasoning_content,
        "tool_call_id": msg.tool_call_id,
        "tool_calls": [
            {
                "id": tc.id,
                "name": tc.name,
                "arguments": tc.arguments if isinstance(tc.arguments, dict) else {},
                "parse_error": tc.parse_error,
            }
            for tc in (msg.tool_calls or [])
        ],
    }
    if msg.usage is not None:
        data["usage"] = {
            "prompt_tokens": msg.usage.prompt_tokens,
            "completion_tokens": msg.usage.completion_tokens,
            "cached_tokens": msg.usage.cached_tokens,
            "estimated": msg.usage.estimated,
        }
    return data


def deserialize_message(data: dict[str, Any]) -> Message:
    """从 JSON 字典还原 Message 对象。"""
    role = Role(data.get("role", "user"))
    tool_calls: list[ToolCall] = []
    for raw_tc in data.get("tool_calls") or []:
        if not isinstance(raw_tc, dict):
            continue
        args = raw_tc.get("arguments")
        tool_calls.append(ToolCall(
            id=str(raw_tc.get("id") or ""),
            name=str(raw_tc.get("name") or ""),
            arguments=args if isinstance(args, dict) else {},
            parse_error=raw_tc.get("parse_error"),
        ))

    usage: Optional[TokenUsage] = None
    raw_usage = data.get("usage")
    if isinstance(raw_usage, dict):
        usage = TokenUsage(
            prompt_tokens=int(raw_usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(raw_usage.get("completion_tokens", 0) or 0),
            cached_tokens=int(raw_usage.get("cached_tokens", 0) or 0),
            estimated=bool(raw_usage.get("estimated", False)),
        )

    return Message(
        role=role,
        content=data.get("content"),
        reasoning_content=data.get("reasoning_content"),
        tool_calls=tool_calls,
        tool_call_id=data.get("tool_call_id"),
        usage=usage,
    )


def serialize_work_history(history: WorkHistory) -> dict[str, Any]:
    return {
        "files_created": list(history.files_created),
        "files_modified": list(history.files_modified),
        "commands_run": list(history.commands_run),
    }


def deserialize_work_history(data: Any) -> WorkHistory:
    if not isinstance(data, dict):
        return WorkHistory()
    return WorkHistory(
        files_created=[str(x) for x in data.get("files_created") or []],
        files_modified=[str(x) for x in data.get("files_modified") or []],
        commands_run=[str(x) for x in data.get("commands_run") or []],
    )


def serialize_memory(memory: ConversationMemory) -> dict[str, Any]:
    return {
        "max_messages": memory.max_messages,
        "max_tokens": memory.max_tokens,
        "summaries": list(memory.summaries),
        "key_decisions": [
            {"content": d.content, "timestamp": d.timestamp}
            for d in memory.key_decisions
        ],
        "files_created": list(memory.files_created),
        "files_modified": list(memory.files_modified),
        "messages": [
            {
                "role": m.role.value,
                "content": m.content,
                "timestamp": m.timestamp,
                "token_count": m.token_count,
                "importance": m.importance,
                "tool_call_id": m.tool_call_id,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "name": tc.name,
                        "arguments": tc.arguments if isinstance(tc.arguments, dict) else {},
                    }
                    if isinstance(tc, ToolCall)
                    else tc
                    for tc in (m.tool_calls or [])
                ],
            }
            for m in memory.messages
        ],
    }


def deserialize_memory(data: Any) -> ConversationMemory:
    if not isinstance(data, dict):
        return ConversationMemory()
    mem = ConversationMemory(
        max_messages=int(data.get("max_messages", 30) or 30),
        max_tokens=int(data.get("max_tokens", 8000) or 8000),
        summaries=[str(s) for s in data.get("summaries") or []],
        key_decisions=[
            KeyDecision(content=str(d.get("content", "")), timestamp=str(d.get("timestamp", "")))
            for d in (data.get("key_decisions") or [])
            if isinstance(d, dict)
        ],
        files_created=[str(x) for x in data.get("files_created") or []],
        files_modified=[str(x) for x in data.get("files_modified") or []],
    )
    for raw in data.get("messages") or []:
        if not isinstance(raw, dict):
            continue
        try:
            role = MessageType(raw.get("role", "user"))
        except ValueError:
            role = MessageType.USER
        raw_tcs = []
        for tc in raw.get("tool_calls") or []:
            if isinstance(tc, dict):
                raw_tcs.append(ToolCall(
                    id=str(tc.get("id") or ""),
                    name=str(tc.get("name") or ""),
                    arguments=tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {},
                ))
        mem.messages.append(MemoryMessage(
            role=role,
            content=str(raw.get("content") or ""),
            timestamp=str(raw.get("timestamp") or ""),
            token_count=int(raw.get("token_count", 0) or 0),
            importance=int(raw.get("importance", 0) or 0),
            tool_calls=raw_tcs,
            tool_call_id=str(raw.get("tool_call_id") or ""),
        ))
    return mem


def save_session(session_id: str, data: dict[str, Any], max_sessions: int = MAX_SAVED_SESSIONS) -> Path:
    """将会话 JSON 写入磁盘，并自动清理超出上限的最旧会话文件。"""
    sessions_dir = get_sessions_dir()
    sessions_dir.mkdir(parents=True, exist_ok=True)
    safe_id = _sanitize_session_id(session_id)
    payload = dict(data)
    payload["session_id"] = safe_id
    payload["updated_at"] = datetime.now().isoformat(timespec="seconds")

    target = sessions_dir / f"{safe_id}.json"
    tmp_path = sessions_dir / f".{safe_id}.{uuid.uuid4().hex[:8]}.tmp"
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    files = sorted(sessions_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old_file in files[max_sessions:]:
        try:
            old_file.unlink()
        except OSError:
            pass
    return target


def list_sessions_with_report(
    working_dir: Optional[str] = None,
    limit: int = 20,
) -> tuple[list[dict[str, Any]], list[str]]:
    """列出已保存会话的摘要信息，并同时返回被跳过的损坏文件名列表。"""
    sessions_dir = get_sessions_dir()
    if not sessions_dir.exists():
        return [], []

    norm_dir = str(Path(working_dir).resolve()).lower() if working_dir else None
    items: list[dict[str, Any]] = []
    corrupted: list[str] = []
    for path in sorted(sessions_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            corrupted.append(path.name)
            continue
        if not isinstance(data, dict):
            corrupted.append(path.name)
            continue
        stored_dir = str(data.get("working_dir") or "")
        if norm_dir and stored_dir:
            try:
                if str(Path(stored_dir).resolve()).lower() != norm_dir:
                    continue
            except OSError:
                continue
        if len(items) >= limit:
            continue
        msgs = data.get("messages") or []
        first_user = next(
            (str(m.get("content") or "") for m in msgs if isinstance(m, dict) and m.get("role") == "user"),
            "",
        )
        items.append({
            "session_id": str(data.get("session_id") or path.stem),
            "updated_at": str(data.get("updated_at") or ""),
            "mode": str(data.get("mode") or ""),
            "working_dir": stored_dir,
            "message_count": len(msgs),
            "preview": first_user.replace("\n", " ")[:50],
            "path": str(path),
        })
    return items, corrupted


def list_sessions(working_dir: Optional[str] = None, limit: int = 20) -> list[dict[str, Any]]:
    """列出已保存会话的摘要信息（按更新时间倒序）。"""
    items, _ = list_sessions_with_report(working_dir=working_dir, limit=limit)
    return items


def load_session(ref: str = "", working_dir: Optional[str] = None) -> Optional[dict[str, Any]]:
    """按编号（1-based）、ID 前缀或留空（最新）加载会话完整数据。"""
    candidates = list_sessions(working_dir=working_dir, limit=MAX_SAVED_SESSIONS)
    if not candidates and working_dir:
        candidates = list_sessions(working_dir=None, limit=MAX_SAVED_SESSIONS)
    if not candidates:
        return None

    target_entry: Optional[dict[str, Any]] = None
    ref_clean = (ref or "").strip()
    if not ref_clean:
        target_entry = candidates[0]
    elif ref_clean.isdigit():
        idx = int(ref_clean) - 1
        if 0 <= idx < len(candidates):
            target_entry = candidates[idx]
    else:
        for entry in candidates:
            if entry["session_id"] == ref_clean or entry["session_id"].startswith(ref_clean):
                target_entry = entry
                break

    if target_entry is None:
        return None

    try:
        data = json.loads(Path(target_entry["path"]).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None
