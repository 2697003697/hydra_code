"""
轻量本地会话持久化模块。
将对话历史、模式、工作历史与记忆摘要保存到 `~/.hydra-code-sessions/`，支持 `/sessions` 与 `/resume`。
"""

import json
import os
import re
import sys
import uuid
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .clients.base import Message, Role, TokenUsage, ToolCall
from .codebase.context import WorkHistory
from .memory import ConversationMemory, KeyDecision, MemoryMessage, MessageType
from .security import ensure_private_permissions, is_reparse_or_symlink

_VALID_ROLE_KEYS = frozenset({"fast", "pro", "sonnet", "opus"})

SESSIONS_DIR_NAME = ".hydra-code-sessions"
MAX_SAVED_SESSIONS = 30
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]")


def get_sessions_dir() -> Path:
    """动态返回会话存储目录路径（支持 HYDRA_HOME 覆盖，默认位于用户主目录）。"""
    override = os.environ.get("HYDRA_HOME", "").strip()
    base = Path(override).expanduser() if override else Path.home()
    return base / SESSIONS_DIR_NAME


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
    if msg.tool_success is not None:
        data["tool_success"] = bool(msg.tool_success)
    if msg.usage is not None:
        data["usage"] = {
            "prompt_tokens": msg.usage.prompt_tokens,
            "completion_tokens": msg.usage.completion_tokens,
            "cached_tokens": msg.usage.cached_tokens,
            "estimated": msg.usage.estimated,
        }
    return data


def _is_valid_opt_str(val: Any) -> bool:
    return val is None or isinstance(val, str)


def _is_valid_int(val: Any, *, min_val: int = 0, max_val: Optional[int] = None) -> bool:
    # 排除 bool（在 Python 中 bool 是 int 子类）
    if isinstance(val, bool) or not isinstance(val, int):
        return False
    if val < min_val:
        return False
    if max_val is not None and val > max_val:
        return False
    return True


def _safe_int(val: Any, default: int, *, min_val: int = 0, max_val: Optional[int] = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        return default
    if val < min_val:
        return default
    if max_val is not None and val > max_val:
        return default
    return val


def _is_str_list(val: Any) -> bool:
    return isinstance(val, list) and all(isinstance(x, str) for x in val)


def _is_valid_tool_calls(val: Any) -> bool:
    if not isinstance(val, list):
        return False
    for tc in val:
        if not isinstance(tc, dict):
            return False
        for key in ("id", "name", "parse_error"):
            if not _is_valid_opt_str(tc.get(key)):
                return False
        args = tc.get("arguments")
        if args is not None and not isinstance(args, dict):
            return False
    return True


def deserialize_message(data: dict[str, Any]) -> Message:
    """从 JSON 字典还原 Message 对象。"""
    raw_role = data.get("role")
    role = Role(raw_role) if isinstance(raw_role, str) and raw_role in {r.value for r in Role} else Role.USER
    tool_calls: list[ToolCall] = []
    raw_tool_calls = data.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        for raw_tc in raw_tool_calls:
            if not isinstance(raw_tc, dict):
                continue
            args = raw_tc.get("arguments")
            raw_id = raw_tc.get("id")
            raw_name = raw_tc.get("name")
            parse_err = raw_tc.get("parse_error")
            tool_calls.append(ToolCall(
                id=raw_id if isinstance(raw_id, str) else "",
                name=raw_name if isinstance(raw_name, str) else "",
                arguments=args if isinstance(args, dict) else {},
                parse_error=parse_err if isinstance(parse_err, str) else None,
            ))

    usage: Optional[TokenUsage] = None
    raw_usage = data.get("usage")
    if isinstance(raw_usage, dict):
        usage = TokenUsage(
            prompt_tokens=_safe_int(raw_usage.get("prompt_tokens"), 0, min_val=0),
            completion_tokens=_safe_int(raw_usage.get("completion_tokens"), 0, min_val=0),
            cached_tokens=_safe_int(raw_usage.get("cached_tokens"), 0, min_val=0),
            estimated=bool(raw_usage.get("estimated", False)),
        )

    content = data.get("content")
    reasoning = data.get("reasoning_content")
    tool_call_id = data.get("tool_call_id")
    raw_tool_success = data.get("tool_success")
    return Message(
        role=role,
        content=content if isinstance(content, str) else None,
        reasoning_content=reasoning if isinstance(reasoning, str) else None,
        tool_calls=tool_calls,
        tool_call_id=tool_call_id if isinstance(tool_call_id, str) else None,
        usage=usage,
        tool_success=raw_tool_success if isinstance(raw_tool_success, bool) else None,
    )


def _norm_dir_key(path_str: str) -> str:
    """Windows 按大小写不敏感归一，POSIX 保留大小写敏感隔离。"""
    resolved = str(Path(path_str).resolve())
    return resolved.lower() if sys.platform == "win32" else resolved


def is_same_working_dir(dir_a: str, dir_b: str) -> bool:
    """判断两个工作目录路径是否指向同一目录。"""
    if not dir_a or not dir_b:
        return False
    try:
        return _norm_dir_key(dir_a) == _norm_dir_key(dir_b)
    except OSError:
        return False


def _apply_private_permissions(path: Path, *, is_dir: bool = False) -> None:
    ensure_private_permissions(path, is_dir=is_dir)


def serialize_work_history(history: WorkHistory) -> dict[str, Any]:
    return {
        "files_created": list(history.files_created),
        "files_modified": list(history.files_modified),
        "files_deleted": list(history.files_deleted),
        "commands_run": list(history.commands_run),
    }


def deserialize_work_history(data: Any) -> WorkHistory:
    if not isinstance(data, dict):
        return WorkHistory()

    def _str_items(key: str) -> list[str]:
        raw = data.get(key)
        return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []

    return WorkHistory(
        files_created=_str_items("files_created"),
        files_modified=_str_items("files_modified"),
        files_deleted=_str_items("files_deleted"),
        commands_run=_str_items("commands_run"),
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

    def _str_items(key: str) -> list[str]:
        raw = data.get(key)
        return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []

    raw_decisions = data.get("key_decisions")
    decisions: list[KeyDecision] = []
    if isinstance(raw_decisions, list):
        for d in raw_decisions:
            if isinstance(d, dict):
                content = d.get("content")
                ts = d.get("timestamp")
                decisions.append(KeyDecision(
                    content=content if isinstance(content, str) else "",
                    timestamp=ts if isinstance(ts, str) else "",
                ))

    mem = ConversationMemory(
        max_messages=_safe_int(data.get("max_messages"), 30, min_val=1, max_val=100_000),
        max_tokens=_safe_int(data.get("max_tokens"), 8000, min_val=1, max_val=10_000_000),
        summaries=_str_items("summaries"),
        key_decisions=decisions,
        files_created=_str_items("files_created"),
        files_modified=_str_items("files_modified"),
    )
    raw_messages = data.get("messages")
    if isinstance(raw_messages, list):
        for raw in raw_messages:
            if not isinstance(raw, dict):
                continue
            raw_role = raw.get("role")
            if isinstance(raw_role, str):
                try:
                    role = MessageType(raw_role)
                except ValueError:
                    role = MessageType.USER
            else:
                role = MessageType.USER
            raw_tcs: list[ToolCall] = []
            tcs_field = raw.get("tool_calls")
            if isinstance(tcs_field, list):
                for tc in tcs_field:
                    if isinstance(tc, dict):
                        raw_id = tc.get("id")
                        raw_name = tc.get("name")
                        raw_tcs.append(ToolCall(
                            id=raw_id if isinstance(raw_id, str) else "",
                            name=raw_name if isinstance(raw_name, str) else "",
                            arguments=tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {},
                        ))
            content = raw.get("content")
            ts = raw.get("timestamp")
            tool_call_id = raw.get("tool_call_id")
            mem.messages.append(MemoryMessage(
                role=role,
                content=content if isinstance(content, str) else "",
                timestamp=ts if isinstance(ts, str) else "",
                token_count=_safe_int(raw.get("token_count"), 0, min_val=0),
                importance=_safe_int(raw.get("importance"), 0, min_val=0),
                tool_calls=raw_tcs,
                tool_call_id=tool_call_id if isinstance(tool_call_id, str) else "",
            ))
    return mem


def save_session(session_id: str, data: dict[str, Any], max_sessions: int = MAX_SAVED_SESSIONS) -> Path:
    """保存最近的会话，超出上限的旧会话中只保留已置顶的记录。"""
    sessions_dir = get_sessions_dir()
    if (sessions_dir.exists() or is_reparse_or_symlink(sessions_dir)) and is_reparse_or_symlink(sessions_dir):
        raise PermissionError(f"拒绝使用符号链接或重解析点作为会话存储目录: {sessions_dir}")
    sessions_dir.mkdir(parents=True, exist_ok=True)
    _apply_private_permissions(sessions_dir, is_dir=True)
    safe_id = _sanitize_session_id(session_id)
    payload = dict(data)
    payload["session_id"] = safe_id
    payload["updated_at"] = datetime.now().isoformat(timespec="seconds")

    target = sessions_dir / f"{safe_id}.json"
    if (target.exists() or is_reparse_or_symlink(target)) and is_reparse_or_symlink(target):
        raise PermissionError(f"拒绝覆盖符号链接或重解析点会话文件: {target}")
    tmp_path = sessions_dir / f".{safe_id}.{uuid.uuid4().hex[:8]}.tmp"
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        if os.name == "nt":
            f = open(tmp_path, "w", encoding="utf-8")
        else:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            f = os.fdopen(fd, "w", encoding="utf-8")
        with f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        _apply_private_permissions(tmp_path, is_dir=False)
        if (target.exists() or is_reparse_or_symlink(target)) and is_reparse_or_symlink(target):
            raise PermissionError(f"拒绝覆盖符号链接或重解析点会话文件: {target}")
        os.replace(tmp_path, target)
        _apply_private_permissions(target, is_dir=False)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    files = sorted(sessions_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old_file in files[max_sessions:]:
        with suppress(OSError):
            if not old_file.with_suffix(".pin").is_file():
                old_file.unlink()
    return target


def _validate_messages(messages: Any) -> bool:
    if messages is None:
        return True
    if not isinstance(messages, list):
        return False
    valid_roles = {r.value for r in Role}
    for item in messages:
        if not isinstance(item, dict):
            return False
        role = item.get("role")
        if not isinstance(role, str) or role not in valid_roles:
            return False
        for key in ("content", "reasoning_content", "tool_call_id"):
            if not _is_valid_opt_str(item.get(key)):
                return False
        tool_success = item.get("tool_success")
        if tool_success is not None and not isinstance(tool_success, bool):
            return False
        tool_calls = item.get("tool_calls")
        if tool_calls is not None and not _is_valid_tool_calls(tool_calls):
            return False
        usage = item.get("usage")
        if usage is not None:
            if not isinstance(usage, dict):
                return False
            for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
                val = usage.get(key)
                if val is not None and not _is_valid_int(val, min_val=0):
                    return False
            est = usage.get("estimated")
            if est is not None and not isinstance(est, bool):
                return False
    return True


def _validate_work_history(data: Any) -> bool:
    if data is None:
        return True
    if not isinstance(data, dict):
        return False
    for key in ("files_created", "files_modified", "files_deleted", "commands_run"):
        val = data.get(key)
        if val is not None and not _is_str_list(val):
            return False
    return True


def _validate_memory(data: Any) -> bool:
    if data is None:
        return True
    if not isinstance(data, dict):
        return False
    max_messages = data.get("max_messages")
    if max_messages is not None and not _is_valid_int(max_messages, min_val=1, max_val=100_000):
        return False
    max_tokens = data.get("max_tokens")
    if max_tokens is not None and not _is_valid_int(max_tokens, min_val=1, max_val=10_000_000):
        return False
    for key in ("summaries", "files_created", "files_modified"):
        val = data.get(key)
        if val is not None and not _is_str_list(val):
            return False
    decisions = data.get("key_decisions")
    if decisions is not None:
        if not isinstance(decisions, list):
            return False
        for d in decisions:
            if not isinstance(d, dict):
                return False
            if not _is_valid_opt_str(d.get("content")) or not _is_valid_opt_str(d.get("timestamp")):
                return False
    mem_msgs = data.get("messages")
    if mem_msgs is not None:
        if not isinstance(mem_msgs, list):
            return False
        valid_mem_roles = {r.value for r in MessageType}
        for m in mem_msgs:
            if not isinstance(m, dict):
                return False
            role = m.get("role")
            if not isinstance(role, str) or role not in valid_mem_roles:
                return False
            for key in ("content", "timestamp", "tool_call_id"):
                if not _is_valid_opt_str(m.get(key)):
                    return False
            for key in ("token_count", "importance"):
                val = m.get(key)
                if val is not None and not _is_valid_int(val, min_val=0):
                    return False
            tool_calls = m.get("tool_calls")
            if tool_calls is not None and not _is_valid_tool_calls(tool_calls):
                return False
    return True


def _load_and_validate_session_file(path: Path) -> Optional[dict[str, Any]]:
    """读取并递归校验会话 JSON 文件结构，编码损坏或嵌套字段非法时返回 None。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("session_id", "updated_at", "mode", "working_dir", "leader_role", "reasoning_effort"):
        if not _is_valid_opt_str(data.get(key)):
            return None
    # 列表中的完整 ID 必须指向当前存档，避免副本或损坏的 ID 操作到另一条会话。
    if data.get("session_id") and data["session_id"] != path.stem:
        return None
    role_efforts = data.get("role_reasoning_efforts")
    if role_efforts is not None:
        if not isinstance(role_efforts, dict):
            return None
        for r_key, r_val in role_efforts.items():
            if not isinstance(r_key, str) or r_key.lower() not in _VALID_ROLE_KEYS:
                return None
            if not isinstance(r_val, str):
                return None
    if not _validate_messages(data.get("messages")):
        return None
    if not _validate_work_history(data.get("work_history")):
        return None
    if not _validate_memory(data.get("memory")):
        return None
    return data


def _session_path_for_update(session_id: str, working_dir: Optional[str]) -> Path:
    """写操作只接受完整 ID，禁止按编号、前缀或清洗后的 ID 匹配。"""
    if not session_id or _SAFE_ID_RE.search(session_id):
        raise FileNotFoundError("会话 ID 无效。")
    directory = get_sessions_dir()
    path = directory / f"{session_id}.json"
    if any(is_reparse_or_symlink(p) for p in (directory, path, path.with_suffix(".pin"))):
        raise PermissionError("无法修改符号链接或重解析点上的会话。")
    data = _load_and_validate_session_file(path) if path.is_file() else None
    if data is None:
        raise FileNotFoundError("未找到该历史会话。")
    if working_dir and not is_same_working_dir(data.get("working_dir") or "", working_dir):
        raise FileNotFoundError("当前目录下未找到该历史会话。")
    return path


def set_session_pinned(session_id: str, pinned: bool, *, working_dir: Optional[str] = None) -> None:
    """使用独立的空标记文件，避免改动对话时间或被下一轮自动保存覆盖。"""
    marker = _session_path_for_update(session_id, working_dir).with_suffix(".pin")
    if pinned:
        if not marker.is_file():
            marker.touch(mode=0o600, exist_ok=False)
    else:
        marker.unlink(missing_ok=True)


def delete_session(session_id: str, *, working_dir: Optional[str] = None) -> None:
    """删除指定会话的本地存档及置顶标记。"""
    path = _session_path_for_update(session_id, working_dir)
    path.unlink()
    with suppress(OSError):
        path.with_suffix(".pin").unlink(missing_ok=True)


_PLAN_EXEC_MARKER = "\n\n请严格按以下已批准方案执行并完成验证：\n"
_ATTACHED_CONTEXT_RE = re.compile(r"\s*<attached_context>[\s\S]*?(?:</attached_context>|$)")


def _clean_session_preview(text: str, limit: int = 50) -> str:
    """剥离附件展开块与已批准方案正文，避免会话摘要混入内部上下文。"""
    cleaned = str(text or "")
    if _PLAN_EXEC_MARKER in cleaned:
        cleaned = cleaned.split(_PLAN_EXEC_MARKER, 1)[0]
    cleaned = _ATTACHED_CONTEXT_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


def list_sessions_with_report(
    working_dir: Optional[str] = None,
    limit: Optional[int] = 20,
) -> tuple[list[dict[str, Any]], list[str]]:
    """列出已保存会话的摘要信息，并同时返回被跳过的损坏文件名列表。"""
    sessions_dir = get_sessions_dir()
    if not sessions_dir.exists():
        return [], []

    norm_dir = _norm_dir_key(working_dir) if working_dir else None
    items: list[dict[str, Any]] = []
    corrupted: list[str] = []
    for path in sorted(sessions_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        data = _load_and_validate_session_file(path)
        if data is None:
            corrupted.append(path.name)
            continue
        stored_dir = data.get("working_dir") or ""
        if norm_dir:
            if not stored_dir:
                continue
            try:
                if _norm_dir_key(stored_dir) != norm_dir:
                    continue
            except OSError:
                continue
        if limit is not None and len(items) >= limit:
            continue
        msgs = data.get("messages") or []
        first_user = next(
            (str(m.get("content") or "") for m in msgs if isinstance(m, dict) and m.get("role") == "user"),
            "",
        )
        items.append({
            "session_id": data.get("session_id") or path.stem,
            "pinned": path.with_suffix(".pin").is_file(),
            "updated_at": data.get("updated_at") or "",
            "mode": data.get("mode") or "",
            "working_dir": stored_dir,
            "message_count": len(msgs),
            "preview": _clean_session_preview(first_user),
            "path": str(path),
        })
    return items, corrupted


def list_sessions(working_dir: Optional[str] = None, limit: Optional[int] = 20) -> list[dict[str, Any]]:
    """列出已保存会话的摘要信息（按更新时间倒序）。"""
    items, _ = list_sessions_with_report(working_dir=working_dir, limit=limit)
    return items


def load_session(
    ref: str = "",
    working_dir: Optional[str] = None,
    *,
    include_all: bool = False,
) -> Optional[dict[str, Any]]:
    """按编号（1-based）、ID 前缀或留空（最新）加载会话；默认严格限定当前工作目录。"""
    scope_dir = None if include_all else working_dir
    candidates = list_sessions(working_dir=scope_dir, limit=None)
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
    if target_entry is None and ref_clean:
        for entry in candidates:
            if entry["session_id"] == ref_clean or entry["session_id"].startswith(ref_clean):
                target_entry = entry
                break

    if target_entry is None:
        return None

    return _load_and_validate_session_file(Path(target_entry["path"]))
