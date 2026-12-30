"""
多模型编排共享辅助函数。
"""

import json
import posixpath
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional, Sequence

from ..clients.base import Message, Role, ToolDefinition
from ..config import DEFAULT_CONTEXT_WINDOW
from ..memory import count_tokens


def clip_head_tail(text: str, limit: int, *, head_ratio: float = 0.6) -> str:
    """按头尾比例截断长文本，同时保留开头概览与结尾结论或报错信息。"""
    if not text or limit <= 0 or len(text) <= limit:
        return text
    if limit < 40:
        return text[:limit]
    ratio = min(max(head_ratio, 0.2), 0.8)
    head_len = int((limit - 28) * ratio)
    tail_len = max(1, limit - 28 - head_len)
    omitted = len(text) - head_len - tail_len
    if omitted <= 0:
        return text
    marker = f"\n... [中间已省略 {omitted} 字符] ...\n"
    if len(marker) + head_len + tail_len > limit:
        avail = max(2, limit - len(marker))
        head_len = max(1, int(avail * ratio))
        tail_len = max(1, avail - head_len)
        omitted = len(text) - head_len - tail_len
        marker = f"\n... [中间已省略 {omitted} 字符] ...\n"
    return text[:head_len] + marker + text[-tail_len:]


_WIN_ABS_PATH_RE = re.compile(r"^[a-zA-Z]:/")


def normalize_workspace_rel_path(
    path_str: str,
    working_dir: Optional[str | Path] = None,
) -> Optional[str]:
    """将工作区相对或绝对路径统一归一化为 POSIX 相对路径；越界或无法安全解析时返回 None。"""
    raw = (path_str or "").strip()
    if not raw:
        return None
    raw_posix = raw.replace("\\", "/")
    is_abs = (
        raw_posix.startswith("/")
        or bool(_WIN_ABS_PATH_RE.match(raw_posix))
        or Path(raw).is_absolute()
    )
    if is_abs:
        if working_dir is None:
            return None
        try:
            root = Path(working_dir).resolve()
            resolved = Path(raw).resolve()
            if resolved == root:
                return "."
            if not resolved.is_relative_to(root):
                return None
            p = resolved.relative_to(root).as_posix()
        except (OSError, ValueError):
            return None
    else:
        p = re.sub(r"/+", "/", raw_posix)
        p = posixpath.normpath(p)
        while p.startswith("./"):
            p = p[2:]
        p = p.rstrip("/")
        if p == ".." or p.startswith("../"):
            return None
        if not p or p == ".":
            return "."
    if sys.platform == "win32":
        p = p.lower()
    return p


_BLOCKED_CMD_MARKERS = (
    "denied by user",
    "只读规划模式",
    "非交互模式禁止",
    "并发写冲突",
    "工具未执行",
    "unknown tool",
    "no command provided",
    "not allowed",
)


def did_command_actually_run(tool_call: Any, result: Any) -> bool:
    """判断 run_command 是否实际执行过（非零退出码仍视为已执行，门禁拒绝或解析错误视为未执行）。"""
    if getattr(tool_call, "parse_error", None):
        return False
    if getattr(result, "success", False):
        return True
    err_text = str(getattr(result, "error", "") or "").lower()
    if not err_text:
        return True
    return not any(marker in err_text for marker in _BLOCKED_CMD_MARKERS)


def _estimate_message_tokens(msg: Message) -> int:
    parts = [getattr(msg, "content", None) or ""]
    rc = getattr(msg, "reasoning_content", None)
    if rc:
        parts.append(rc)
    if msg.tool_call_id:
        parts.append(msg.tool_call_id)
    for tc in getattr(msg, "tool_calls", None) or []:
        parts.append(tc.id or "")
        parts.append(getattr(tc, "name", "") or "")
        try:
            parts.append(json.dumps(getattr(tc, "arguments", None), ensure_ascii=False))
        except (TypeError, ValueError, AttributeError):
            parts.append(str(tc))
    return count_tokens("\n".join(parts)) + 4


def clip_tool_output(msg: Message, limit: int, *, recent: bool = False) -> str:
    """在字符预算内保留工具输出头尾，以及落在预览中间的回读指引。"""
    text = msg.content or ""
    if len(text) <= limit:
        return text
    marker = "[工具输出已截断]" if recent else "\n...[已为控制上下文长度而截断]\n"
    if limit <= len(marker):
        return marker[:max(0, limit)]
    available = limit - len(marker)
    hint = ""
    spill_path = msg.tool_metadata.get("spill_path")
    if spill_path:
        hint = f'\n[完整输出可用 read_file(file_path="{spill_path}", offset=1, limit=200) 回读]\n'
    else:
        # 兼容已在分页尾注之后拼接协作信息的历史结果。
        before, sep, _ = text.rpartition("\n\n[新共享发现]\n")
        if sep:
            footer = before.rsplit("\n", 1)[-1]
            if footer.startswith("[第 ") and "offset=" in footer and len(footer) <= 300:
                hint = footer + "\n"
    if len(hint) > available:
        hint = ""
    available -= len(hint)
    tail = available // 2 if recent else min(300, available // 4)
    # 小预算下按比例分配可能只保留半条分页提示。空间允许时，保留整行。
    footer = text.rsplit("\n", 1)[-1]
    if footer.startswith(("[第 ", "[共 ")) and "offset=" in footer and len(footer) <= min(300, available):
        tail = max(tail, len(footer))
    return text[:available - tail] + marker + hint + (text[-tail:] if tail else "")


def guard_messages_for_window(
    messages: Sequence[Message],
    context_window: int,
    *,
    task_index: Optional[int] = None,
    tool_tokens: int = 0,
    keep_recent_tools: int = 4,
    old_tool_limit: int = 2000,
) -> list[Message]:
    """保留系统提示、当前任务与最近的调用结果，按完整轮次淘汰旧历史。"""
    if not messages:
        return []
    window = int(context_window or DEFAULT_CONTEXT_WINDOW)
    # 工具定义占用输入空间。小窗口也必须给回复留出空间。
    budget = min(int(window * 0.72), window - tool_tokens - max(1, min(1024, window // 8)))
    if sum(_estimate_message_tokens(m) for m in messages) <= budget:
        return messages if isinstance(messages, list) else list(messages)

    result = list(messages)
    tool_indices = [i for i, m in enumerate(result) if m.role == Role.TOOL]
    for i in tool_indices[:max(0, len(tool_indices) - keep_recent_tools)]:
        if len(result[i].content or "") > old_tool_limit:
            result[i] = replace(result[i], content=clip_tool_output(result[i], old_tool_limit))
    last_user_idx = max(
        (i for i, m in enumerate(result) if m.role == Role.USER),
        default=0,
    )
    for i, msg in enumerate(result):
        if msg.reasoning_content and (i < last_user_idx or not msg.tool_calls):
            result[i] = replace(msg, reasoning_content=None)

    sizes = [_estimate_message_tokens(m) for m in result]
    used = sum(sizes)
    if used <= budget:
        return result

    # 自动提醒和返工反馈也使用 USER 角色。调用方可显式指定真正的任务起点。
    first = int(result[0].role == Role.SYSTEM)
    users = [i for i, m in enumerate(result) if m.role == Role.USER]
    if task_index is None:
        task_index = users[-1] if users else first
    start = first
    for boundary in users:
        if boundary > task_index or used <= budget:
            break
        used -= sum(sizes[start:boundary])
        start = boundary
    current = result[:first] + result[start:]
    if used <= budget:
        return current

    # 当前任务可能已连续调用工具多轮。仅整组移除旧调用及其结果，保留最新一组。
    calls = [i for i, m in enumerate(current) if m.role == Role.ASSISTANT and m.tool_calls]
    discard: set[int] = set()
    for i in calls[:-1]:
        if used <= budget:
            break
        end = i + 1
        while end < len(current) and current[end].role == Role.TOOL:
            end += 1
        used -= sum(_estimate_message_tokens(m) for m in current[i:end])
        discard.update(range(i, end))
    current = [m for i, m in enumerate(current) if i not in discard]
    if used <= budget:
        return current

    # 最后一组也可能单独超窗。先只截断结果正文，仍超窗时再清理 reasoning_content。
    fixed = sum(_estimate_message_tokens(m) for m in current if m.role != Role.TOOL)
    outputs = [m for m in current if m.role == Role.TOOL]
    remaining = budget - fixed
    if sum(_estimate_message_tokens(m) for m in outputs) <= remaining:
        return current

    def shorten(msg: Message, limit: int) -> Message:
        if len(msg.content or "") <= limit:
            return msg
        return replace(msg, content=clip_tool_output(msg, limit, recent=True))

    minimum = len("[工具输出已截断]")
    min_outputs = sum(_estimate_message_tokens(shorten(m, minimum)) for m in outputs)
    if not outputs or min_outputs > remaining:
        current = [replace(m, reasoning_content=None) if m.reasoning_content else m for m in current]
        fixed = sum(_estimate_message_tokens(m) for m in current if m.role != Role.TOOL)
        remaining = budget - fixed
        if sum(_estimate_message_tokens(m) for m in outputs) <= remaining:
            return current
        if not outputs or min_outputs > remaining:
            raise ValueError(f"当前任务和必要上下文超出模型上下文窗口（{window} tokens），请缩短输入或减少附件。")
    lo, hi = minimum, max(len(m.content or "") for m in outputs)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if sum(_estimate_message_tokens(shorten(m, mid)) for m in outputs) <= remaining:
            lo = mid
        else:
            hi = mid - 1
    return [shorten(m, lo) if m.role == Role.TOOL else m for m in current]


def estimate_tool_tokens(tools: Optional[Sequence[ToolDefinition]]) -> int:
    """用发送给客户端的完整工具定义估算输入开销。"""
    if not tools:
        return 0
    return count_tokens(json.dumps(
        [tool.to_dict() for tool in tools], ensure_ascii=False, separators=(",", ":")
    ))


def fit_model_request(
    messages: list[Message], tools: Optional[Sequence[ToolDefinition]], window: int, max_tokens: int,
    *, task_index: int = 1,
) -> tuple[list[Message], int]:
    """同一预算下核算工具定义、消息和本轮最大输出。"""
    tool_tokens = estimate_tool_tokens(tools)
    guarded = guard_messages_for_window(
        messages, window, task_index=task_index, tool_tokens=tool_tokens
    )
    remaining = window - tool_tokens - sum(_estimate_message_tokens(m) for m in guarded)
    if remaining <= 0:
        raise ValueError(f"上下文窗口（{window} tokens）不足，无法生成回复。")
    return guarded, min(remaining, max_tokens)


def _norm_target_path(path_str: str, working_dir: Optional[str | Path] = None) -> str:
    normalized = normalize_workspace_rel_path(path_str, working_dir=working_dir)
    return normalized if normalized is not None else ".."


def is_within_target_files(
    rel_path: str,
    target_files: Sequence[str],
    *,
    working_dir: Optional[str | Path] = None,
) -> bool:
    """校验待写路径是否位于声明的 `target_files` 范围内（禁止 `..` 穿越、根斜杠通配与反向写父目录）。"""
    if not target_files:
        return True
    rel = normalize_workspace_rel_path(rel_path, working_dir=working_dir)
    if rel is None:
        return False
    for raw_target in target_files:
        target = normalize_workspace_rel_path(raw_target, working_dir=working_dir)
        if target is None:
            continue
        if target == "." or rel == target or rel.startswith(target + "/"):
            return True
    return False


def extract_json(text: str) -> Optional[str]:
    """从模型文本响应中提取首个合法 JSON 对象字符串。

    优先检查带 `json` 标记的代码块，其次普通代码块，最后使用感知字符串与转义的
    花括号深度扫描器回退匹配。
    """
    if not text:
        return None
    tagged_blocks: list[str] = []
    plain_blocks: list[str] = []
    for m in re.finditer(r'```(json)?\s*([\s\S]*?)\s*```', text, re.IGNORECASE):
        candidate = m.group(2).strip()
        if m.group(1):
            tagged_blocks.append(candidate)
        else:
            plain_blocks.append(candidate)
    for candidate in tagged_blocks + plain_blocks:
        if not candidate:
            continue
        try:
            if isinstance(json.loads(candidate), dict):
                return candidate
        except json.JSONDecodeError:
            continue

    decoder = json.JSONDecoder()
    idx = 0
    while True:
        start = text.find("{", idx)
        if start == -1:
            return None
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            idx = start + 1
            continue
        if isinstance(obj, dict):
            return text[start:end]
        idx = start + 1
