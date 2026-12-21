"""
API 调用与 Token 统计跟踪。
"""

from dataclasses import dataclass, field
from typing import Any, Dict


@dataclass
class RoleUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    estimated_calls: int = 0


@dataclass
class APICallStats:
    total_calls: int = 0
    calls_by_role: Dict[str, int] = field(default_factory=dict)
    total_tokens_estimate: int = 0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_cached_tokens: int = 0
    usage_by_role: Dict[str, RoleUsage] = field(default_factory=dict)
    has_estimated: bool = False

    def record_call(self, role: str = "unknown", tokens_estimate: int = 0):
        self.total_calls += 1
        self.calls_by_role[role] = self.calls_by_role.get(role, 0) + 1
        self.total_tokens_estimate += tokens_estimate
        role_usage = self.usage_by_role.setdefault(role, RoleUsage())
        role_usage.calls += 1

    def record_usage(self, role: str, usage: Any):
        if usage is None:
            return
        prompt_tokens = max(0, int(getattr(usage, "prompt_tokens", 0) or 0))
        completion_tokens = max(0, int(getattr(usage, "completion_tokens", 0) or 0))
        cached_tokens = max(0, int(getattr(usage, "cached_tokens", 0) or 0))
        estimated = bool(getattr(usage, "estimated", False))

        self.total_prompt_tokens += prompt_tokens
        self.total_completion_tokens += completion_tokens
        self.total_cached_tokens += cached_tokens
        self.total_tokens_estimate += prompt_tokens + completion_tokens
        if estimated:
            self.has_estimated = True

        role_usage = self.usage_by_role.setdefault(role, RoleUsage())
        role_usage.prompt_tokens += prompt_tokens
        role_usage.completion_tokens += completion_tokens
        role_usage.cached_tokens += cached_tokens
        if estimated:
            role_usage.estimated_calls += 1

    def reset(self):
        self.total_calls = 0
        self.calls_by_role.clear()
        self.total_tokens_estimate = 0
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_cached_tokens = 0
        self.usage_by_role.clear()
        self.has_estimated = False

    def format_total_tokens(self) -> str:
        total = self.total_prompt_tokens + self.total_completion_tokens
        if total == 0 and self.total_tokens_estimate > 0:
            return f"~{self.total_tokens_estimate}"
        text = f"输入 {self.total_prompt_tokens} / 输出 {self.total_completion_tokens} / 总计 {total}"
        if self.total_cached_tokens > 0:
            text += f" (缓存命中 {self.total_cached_tokens})"
        if self.has_estimated:
            text += " [含估算]"
        return text

    def get_summary(self) -> str:
        lines = [
            "API调用统计:",
            f"  总调用次数: {self.total_calls}",
        ]
        if self.total_prompt_tokens + self.total_completion_tokens > 0 or self.total_tokens_estimate > 0:
            lines.append(f"  Tokens: {self.format_total_tokens()}")
        if self.calls_by_role:
            lines.append("  按角色:")
            for role, count in self.calls_by_role.items():
                ru = self.usage_by_role.get(role)
                if ru and (ru.prompt_tokens + ru.completion_tokens > 0):
                    total = ru.prompt_tokens + ru.completion_tokens
                    extra = f", 输入 {ru.prompt_tokens} / 输出 {ru.completion_tokens} / 总计 {total}"
                    if ru.cached_tokens > 0:
                        extra += f", 缓存 {ru.cached_tokens}"
                    if ru.estimated_calls > 0:
                        extra += " [含估算]"
                    lines.append(f"    {role}: {count}次{extra}")
                else:
                    lines.append(f"    {role}: {count}次")
        return "\n".join(lines)


_global_stats = APICallStats()


def get_stats() -> APICallStats:
    return _global_stats


def record_call(role: str = "unknown", tokens_estimate: int = 0):
    _global_stats.record_call(role, tokens_estimate)


def record_usage(role: str, usage: Any):
    _global_stats.record_usage(role, usage)


def reset_stats():
    _global_stats.reset()
