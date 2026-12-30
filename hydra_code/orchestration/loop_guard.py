"""
分层循环治理模块：
- 交互模式默认不设固定小轮数硬上限，非交互模式默认使用安全上限；
- 结合实际读取区间、后台任务进度及工具调用序列，先软纠偏、再交还用户或安全停止。
"""

import hashlib
import json
import os
import posixpath
import sys
from collections import deque
from typing import Any, Optional, Sequence


DEFAULT_NON_INTERACTIVE_MAX_TURNS = 50
DEFAULT_REPEAT_THRESHOLD = 3
DEFAULT_STAGNATION_THRESHOLD = 4
DEFAULT_CYCLE_MATCH_LEN = 3
DEFAULT_NON_ADJACENT_REPEAT_THRESHOLD = 3
DEFAULT_SAME_FILE_READ_THRESHOLD = 20
DEFAULT_QUIET_POLL_THRESHOLD = 20
DEFAULT_RECENT_HISTORY_SIZE = 80


def is_interactive_terminal() -> bool:
    """判断当前是否处于可交互的 TTY 终端。"""
    try:
        return bool(
            sys.stdin is not None
            and sys.stdout is not None
            and sys.stdin.isatty()
            and sys.stdout.isatty()
        )
    except (AttributeError, OSError, ValueError):
        return False


def resolve_max_turns(configured_max_turns: int, *, interactive: bool) -> Optional[int]:
    """根据配置与运行模式解析生效的最大轮数（None 表示无固定硬上限）。"""
    if configured_max_turns and configured_max_turns > 0:
        return int(configured_max_turns)
    return None if interactive else DEFAULT_NON_INTERACTIVE_MAX_TURNS


def build_loop_warning_message(reason: str, *, allow_ask_user: bool = False) -> str:
    """生成一级软纠偏提示文案。"""
    base = (
        f"[环路预警] 检测到可能陷入重复循环或停滞（{reason}）。"
        "请勿重复之前的相同调用，立刻调整思路、更换工具或排查根因；"
    )
    if allow_ask_user:
        return base + "若存在需求歧义或外部阻塞，可调用 ask_user 向用户确认。"
    return base + "若无法推进，请直接向用户说明当前进展与阻塞原因并请求指示。"


# 文件、版本、实际返回的起止行。空页统一为 (0, 0)，连续越界不构成进展。
_Page = tuple[str, str, int, int]


def _read_page(args: dict, meta: dict) -> Optional[_Page]:
    raw = str(meta.get("read_path") or args.get("file_path") or args.get("path") or "").strip()
    if not raw:
        return None
    path = os.path.normcase(posixpath.normpath(raw.replace("\\", "/")))
    if "read_range" in meta:
        start, end = meta["read_range"]
    else:
        # 兼容只传工具调用的使用者，实际执行路径优先采用工具返回值。
        try:
            start = max(1, int(args.get("offset", 1)))
            end = start + max(1, int(args.get("limit", 500))) - 1
        except (TypeError, ValueError, OverflowError):
            return None
    return path, meta.get("file_digest", ""), start, end


def _fingerprint_calls(
    tool_calls: Sequence[Any], tool_messages: Sequence[Any],
) -> tuple[str, str, list[_Page]]:
    """读操作按返回的页面和任务状态归一化。仅保留摘要，避免长期持有写入正文。"""
    payload: list[str] = []
    names: list[str] = []
    pages: list[_Page] = []
    for i, tc in enumerate(tool_calls):
        name = str(getattr(tc, "name", "") or "")
        args = getattr(tc, "arguments", {})
        msg = tool_messages[i] if i < len(tool_messages) else None
        meta = getattr(msg, "tool_metadata", None) or {}
        value = args
        if (
            name == "read_file"
            and isinstance(args, dict)
            and getattr(msg, "tool_success", None) is not False
        ):
            page = _read_page(args, meta)
            if page is not None:
                pages.append(page)
                value = page
        elif name == "check_command" and "command_state" in meta:
            # 同一任务的耗时、等待秒数和输出选项不改变进度。游标或状态变化时指纹随之变化。
            value = meta["command_state"]
        elif name in ("write_file", "edit_file") and meta.get("file_digest") and isinstance(args, dict):
            value = (args.get("file_path") or args.get("path"), meta["file_digest"])
        try:
            payload.append(json.dumps([name, value], sort_keys=True, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            payload.append(repr([name, value]))
        if name and name not in names:
            names.append(name)
    if len(pages) == len(tool_calls):
        payload.sort()
    fingerprint = hashlib.sha256("\n".join(payload).encode("utf-8", "surrogatepass")).hexdigest()
    label = ", ".join(names[:3])
    if len(names) > 3:
        label += "..."
    return fingerprint, label or "unknown", pages


def _detect_repeated_subsequence(
    recent_fps: Sequence[str],
    match_len: int = DEFAULT_CYCLE_MATCH_LEN,
) -> Optional[int]:
    """检测最近工具序列尾部是否在历史中重复出现，命中时返回周期步数。"""
    if len(recent_fps) < match_len * 2:
        return None
    tail = list(recent_fps[-match_len:])
    if len(set(tail)) == 1:
        return None
    for j in range(len(recent_fps) - match_len * 2, -1, -1):
        if list(recent_fps[j : j + match_len]) == tail:
            return (len(recent_fps) - match_len) - j
    return None


def _already_read(page: _Page, previous: Sequence[_Page]) -> bool:
    """检查旧区间的并集是否已覆盖整页，允许在有重叠的情况下继续向前翻页。"""
    path, version, start, end = page
    if start == 0:
        return True
    for p, v, left, right in previous:
        if (p, v) != (path, version) or right < start:
            continue
        if left > start:
            return False
        start = right + 1
        if start > end:
            return True
    return False


class LoopDetector:
    """两级环路与停滞检测器：首次命中返回 warn，复发返回 halt。"""

    def __init__(
        self,
        repeat_threshold: int = DEFAULT_REPEAT_THRESHOLD,
        stagnation_threshold: int = DEFAULT_STAGNATION_THRESHOLD,
        non_adjacent_repeat_threshold: int = DEFAULT_NON_ADJACENT_REPEAT_THRESHOLD,
        same_file_read_threshold: int = DEFAULT_SAME_FILE_READ_THRESHOLD,
        cycle_match_len: int = DEFAULT_CYCLE_MATCH_LEN,
    ):
        self.repeat_threshold = max(2, int(repeat_threshold))
        self.stagnation_threshold = max(2, int(stagnation_threshold))
        self.non_adjacent_repeat_threshold = max(2, int(non_adjacent_repeat_threshold))
        self.same_file_read_threshold = max(2, int(same_file_read_threshold))
        self.cycle_match_len = max(2, int(cycle_match_len))
        self._last_fingerprint: Optional[str] = None
        self._repeat_streak: int = 0
        self._all_failed_streak: int = 0
        self._raw_recent_fps: deque[str] = deque(maxlen=DEFAULT_RECENT_HISTORY_SIZE)
        self._recent_fps: deque[str] = deque(maxlen=DEFAULT_RECENT_HISTORY_SIZE)
        self._recent_pages: deque[list[_Page]] = deque(maxlen=DEFAULT_RECENT_HISTORY_SIZE)
        self._last_read_targets: frozenset[tuple[str, str]] = frozenset()
        self._stale_reads = 0
        self._warning_ttl = 0
        self.warning_count: int = 0

    def record_turn(
        self,
        tool_calls: Sequence[Any],
        *,
        any_succeeded: bool,
        any_mutated: bool,
        tool_messages: Sequence[Any] = (),
    ) -> tuple[str, str]:
        """记录一轮工具调用并返回 (动作, 原因)，动作取 ok / warn / halt。"""
        if not tool_calls:
            return "ok", ""

        fp, names, pages = _fingerprint_calls(tool_calls, tool_messages)
        self._warning_ttl = max(0, self._warning_ttl - 1)
        if fp == self._last_fingerprint:
            self._repeat_streak += 1
        else:
            self._last_fingerprint = fp
            self._repeat_streak = 1
        self._raw_recent_fps.append(fp)
        self._recent_fps.append(fp)
        repeats = self._recent_fps.count(fp)

        if not any_succeeded:
            self._all_failed_streak += 1
        else:
            self._all_failed_streak = 0

        targets = frozenset(page[:2] for page in pages) if len(pages) == len(tool_calls) else frozenset()
        if targets and targets == self._last_read_targets:
            previous = sorted(page for batch in self._recent_pages for page in batch if page[:2] in targets)
            stale = all(_already_read(page, previous) for page in pages)
            self._stale_reads = self._stale_reads + 1 if stale else 0
        else:
            self._stale_reads = 0
        self._last_read_targets = targets
        self._recent_pages.append(pages)

        # 只在待匹配的尾段含变更时跨写入比较，避免写后复查旧页面被识别为周期。
        changed = any_succeeded and any_mutated
        history = (
            self._raw_recent_fps
            if changed or len(self._recent_fps) < self.cycle_match_len
            else self._recent_fps
        )

        reason = ""
        # 正在阻塞等待的静默构建可能很久没有新输出。按相同任务状态限次，
        # 首次看到新进度或退出码时允许模型读取结果。非阻塞轮询仍遵守常规阈值。
        poll = {}
        if len(tool_calls) == len(tool_messages) == 1 and getattr(tool_calls[0], "name", "") == "check_command":
            poll = getattr(tool_messages[0], "tool_metadata", None) or {}
        if "command_state" in poll and repeats == 1:
            self._warning_ttl = 0
        if poll.get("waiting"):
            if repeats >= DEFAULT_QUIET_POLL_THRESHOLD:
                reason = f"后台任务已等待 {repeats} 次仍无新输出或状态变化（{names}）"
        elif self._repeat_streak >= self.repeat_threshold:
            reason = f"连续 {self._repeat_streak} 轮执行了等效的工具调用（{names}）"
        elif (
            len(self._raw_recent_fps) >= 4
            and self._raw_recent_fps[-1] == self._raw_recent_fps[-3]
            and self._raw_recent_fps[-2] == self._raw_recent_fps[-4]
            and self._raw_recent_fps[-1] != self._raw_recent_fps[-2]
        ):
            reason = f"连续在相同工具调用间来回反复（{names}）"
        elif (period := _detect_repeated_subsequence(list(history), self.cycle_match_len)) is not None:
            reason = f"重复执行了 {period} 步循环工具序列（{names}）"
        elif repeats >= self.non_adjacent_repeat_threshold:
            reason = f"近期无文件变更期间第 {repeats} 次重复执行等效工具调用（{names}）"
        elif targets and self._stale_reads >= self.same_file_read_threshold:
            target = next(iter(targets))[0] if len(targets) == 1 else f"{len(targets)} 个文件"
            reason = (
                f"已连续 {self._stale_reads} 轮重复读取（{target}）且未获得新行，"
                "请改用 search_code 精准定位或直接推进任务"
            )
        elif self._all_failed_streak >= self.stagnation_threshold:
            reason = f"连续 {self._all_failed_streak} 轮所有工具调用均失败且无进展"

        if changed:
            self._recent_fps.clear()
            self._recent_pages.clear()
            self._last_read_targets = frozenset()
            self._stale_reads = 0

        if reason:
            if not self._warning_ttl:
                self._warning_ttl = DEFAULT_RECENT_HISTORY_SIZE
                self.warning_count += 1
                return "warn", reason
            return "halt", f"软纠偏后仍存在循环或停滞：{reason}"

        if changed:
            self._warning_ttl = 0
        return "ok", ""

    def reset_after_user_guidance(self) -> None:
        """在用户主动介入补充指示或澄清需求后重置检测状态。"""
        self._last_fingerprint = None
        self._repeat_streak = 0
        self._all_failed_streak = 0
        self._raw_recent_fps.clear()
        self._recent_fps.clear()
        self._recent_pages.clear()
        self._last_read_targets = frozenset()
        self._stale_reads = 0
        self._warning_ttl = 0
