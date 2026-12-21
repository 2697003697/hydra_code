"""
分层循环治理模块：
- 交互模式默认不设固定小轮数硬上限，非交互模式默认使用安全上限；
- 通过两级环路/停滞检测（指纹重复、ping-pong 往返、连续全失败）先软纠偏、再交还用户或安全停止。
"""

import json
import sys
from collections import deque
from typing import Any, Optional, Sequence


DEFAULT_NON_INTERACTIVE_MAX_TURNS = 50
DEFAULT_REPEAT_THRESHOLD = 3
DEFAULT_STAGNATION_THRESHOLD = 4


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


def _fingerprint_calls(tool_calls: Sequence[Any]) -> tuple[str, str]:
    """返回本轮工具调用的规范指纹和简短工具名标签。"""
    payload = []
    names: list[str] = []
    for tc in tool_calls:
        name = str(getattr(tc, "name", "") or "")
        args = getattr(tc, "arguments", {})
        payload.append([name, args])
        if name and name not in names:
            names.append(name)
    try:
        fingerprint = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        fingerprint = repr(payload)
    label = ", ".join(names[:3])
    if len(names) > 3:
        label += "..."
    return fingerprint, label or "unknown"


class LoopDetector:
    """两级环路与停滞检测器：首次命中返回 warn，复发返回 halt。"""

    def __init__(
        self,
        repeat_threshold: int = DEFAULT_REPEAT_THRESHOLD,
        stagnation_threshold: int = DEFAULT_STAGNATION_THRESHOLD,
    ):
        self.repeat_threshold = max(2, int(repeat_threshold))
        self.stagnation_threshold = max(2, int(stagnation_threshold))
        self._last_fingerprint: Optional[str] = None
        self._repeat_streak: int = 0
        self._all_failed_streak: int = 0
        self._recent_fps: deque[str] = deque(maxlen=6)
        self._warned: bool = False
        self.warning_count: int = 0

    def record_turn(
        self,
        tool_calls: Sequence[Any],
        *,
        any_succeeded: bool,
        any_mutated: bool,
    ) -> tuple[str, str]:
        """记录一轮工具调用并返回 (动作, 原因)，动作取 ok / warn / halt。"""
        if not tool_calls:
            return "ok", ""

        fp, names = _fingerprint_calls(tool_calls)
        if fp == self._last_fingerprint:
            self._repeat_streak += 1
        else:
            self._last_fingerprint = fp
            self._repeat_streak = 1
        self._recent_fps.append(fp)

        if not any_succeeded:
            self._all_failed_streak += 1
        else:
            self._all_failed_streak = 0

        reason = ""
        if self._repeat_streak >= self.repeat_threshold:
            reason = f"连续 {self._repeat_streak} 轮执行了完全相同的工具调用（{names}）"
        elif (
            len(self._recent_fps) >= 4
            and self._recent_fps[-1] == self._recent_fps[-3]
            and self._recent_fps[-2] == self._recent_fps[-4]
            and self._recent_fps[-1] != self._recent_fps[-2]
        ):
            reason = f"连续在相同工具调用间来回反复（{names}）"
        elif self._all_failed_streak >= self.stagnation_threshold:
            reason = f"连续 {self._all_failed_streak} 轮所有工具调用均失败且无进展"

        if reason:
            if not self._warned:
                self._warned = True
                self.warning_count += 1
                return "warn", reason
            return "halt", f"软纠偏后仍存在循环或停滞：{reason}"

        if any_succeeded and any_mutated:
            self._warned = False
        return "ok", ""

    def reset_after_user_guidance(self) -> None:
        """在用户主动介入补充指示或澄清需求后重置检测状态。"""
        self._last_fingerprint = None
        self._repeat_streak = 0
        self._all_failed_streak = 0
        self._recent_fps.clear()
        self._warned = False
