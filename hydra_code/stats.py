"""
API 调用与 Token 统计跟踪。
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, Optional


@dataclass
class RolePricing:
    input_price_per_1m: float = 0.0
    output_price_per_1m: float = 0.0
    cached_price_per_1m: Optional[float] = None
    currency: str = "USD"


@dataclass
class RoleUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    estimated_calls: int = 0


def _normalize_role(role: Any) -> str:
    return (str(role).strip().lower() if role is not None else "") or "unknown"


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
        role_key = _normalize_role(role)
        self.total_calls += 1
        self.calls_by_role[role_key] = self.calls_by_role.get(role_key, 0) + 1
        self.total_tokens_estimate += tokens_estimate
        role_usage = self.usage_by_role.setdefault(role_key, RoleUsage())
        role_usage.calls += 1

    def record_usage(self, role: str, usage: Any):
        if usage is None:
            return
        role_key = _normalize_role(role)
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

        role_usage = self.usage_by_role.setdefault(role_key, RoleUsage())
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

    def estimate_cost(
        self,
        pricing_map: Optional[Dict[str, RolePricing]] = None,
    ) -> Dict[str, float]:
        """按已配置的角色单价核算分币种估算费用（未配置单价的角色不计入）。"""
        effective = _active_pricing() if pricing_map is None else {
            _normalize_role(k): v for k, v in pricing_map.items()
        }
        if not effective:
            return {}
        totals: Dict[str, float] = {}
        for role, ru in self.usage_by_role.items():
            pricing = effective.get(_normalize_role(role))
            if pricing is None:
                continue
            cached = min(ru.cached_tokens, ru.prompt_tokens)
            uncached = max(0, ru.prompt_tokens - cached)
            cached_rate = (
                pricing.cached_price_per_1m
                if pricing.cached_price_per_1m is not None
                else pricing.input_price_per_1m
            )
            cost = (
                uncached * pricing.input_price_per_1m
                + cached * cached_rate
                + ru.completion_tokens * pricing.output_price_per_1m
            ) / 1_000_000.0
            currency = pricing.currency or "USD"
            totals[currency] = totals.get(currency, 0.0) + cost
        return {cur: round(val, 6) for cur, val in totals.items()}

    def format_cost(
        self,
        pricing_map: Optional[Dict[str, RolePricing]] = None,
    ) -> str:
        costs = self.estimate_cost(pricing_map)
        if not costs:
            return ""
        parts = [f"{cur} {val:.4f}" for cur, val in sorted(costs.items())]
        return " + ".join(parts)

    def to_dict(
        self,
        pricing_map: Optional[Dict[str, RolePricing]] = None,
    ) -> Dict[str, Any]:
        """导出为可 JSON 序列化的统计字典。"""
        by_role: Dict[str, Dict[str, Any]] = {}
        for role, count in self.calls_by_role.items():
            ru = self.usage_by_role.get(role, RoleUsage())
            by_role[role] = {
                "calls": count,
                "prompt_tokens": ru.prompt_tokens,
                "completion_tokens": ru.completion_tokens,
                "cached_tokens": ru.cached_tokens,
                "total_tokens": ru.prompt_tokens + ru.completion_tokens,
                "estimated_calls": ru.estimated_calls,
            }
        total_tokens = self.total_prompt_tokens + self.total_completion_tokens
        return {
            "total_calls": self.total_calls,
            "prompt_tokens": self.total_prompt_tokens,
            "completion_tokens": self.total_completion_tokens,
            "cached_tokens": self.total_cached_tokens,
            "total_tokens": total_tokens,
            "has_estimated": self.has_estimated,
            "estimated_cost": self.estimate_cost(pricing_map),
            "by_role": by_role,
        }

    def get_summary(self) -> str:
        lines = [
            "API调用统计:",
            f"  总调用次数: {self.total_calls}",
        ]
        if self.total_prompt_tokens + self.total_completion_tokens > 0 or self.total_tokens_estimate > 0:
            lines.append(f"  Tokens: {self.format_total_tokens()}")
        cost_str = self.format_cost()
        if cost_str:
            lines.append(f"  估算费用: {cost_str}")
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


@dataclass
class StatsScope:
    """同一会话的各轮请求及子任务共用一份统计，其他会话独立计价。"""
    turn: APICallStats = field(default_factory=APICallStats)
    session: APICallStats = field(default_factory=APICallStats)
    pricing: Dict[str, RolePricing] = field(default_factory=dict)

    @contextmanager
    def activate(self):
        token = _STATS_SCOPE.set(self)
        try:
            yield self.turn, self.session
        finally:
            _STATS_SCOPE.reset(token)

    def turn_dict(self) -> Dict[str, Any]:
        return self.turn.to_dict(self.pricing)

    def session_dict(self) -> Dict[str, Any]:
        return self.session.to_dict(self.pricing)

    def configure_pricing(self, pricing_map: Optional[Dict[str, Dict[str, Any]]]) -> None:
        """配置各角色每百万 Token 单价映射（空字典表示清除单价）。"""
        target = self.pricing
        target.clear()
        if not pricing_map:
            return
        for role, cfg in pricing_map.items():
            if not isinstance(cfg, dict):
                continue
            target[_normalize_role(role)] = RolePricing(
                input_price_per_1m=float(cfg.get("input_price_per_1m") or 0.0),
                output_price_per_1m=float(cfg.get("output_price_per_1m") or 0.0),
                cached_price_per_1m=(
                    float(cfg["cached_price_per_1m"])
                    if cfg.get("cached_price_per_1m") is not None
                    else None
                ),
                currency=str(cfg.get("currency") or "USD").strip() or "USD",
            )


# 独立使用本模块时保留原有的进程级统计，ChatSession 始终绑定自己的实例。
_default_scope = StatsScope()
_STATS_SCOPE: ContextVar[StatsScope] = ContextVar("hydra_stats_scope", default=_default_scope)
_STATS_LISTENER: ContextVar[Optional[Callable[[], None]]] = ContextVar(
    "hydra_stats_listener", default=None
)


def _active_turn_stats() -> APICallStats:
    return _STATS_SCOPE.get().turn


def _active_session_stats() -> APICallStats:
    return _STATS_SCOPE.get().session


def _active_pricing() -> Dict[str, RolePricing]:
    return _STATS_SCOPE.get().pricing


def use_stats_scope(
    turn_stats: Optional[APICallStats] = None,
    session_stats: Optional[APICallStats] = None,
    pricing_map: Optional[Dict[str, RolePricing]] = None,
):
    """临时绑定一份独立的统计，未指定单价时复制当前计价表。"""
    pricing = _active_pricing() if pricing_map is None else pricing_map
    return StatsScope(
        turn=turn_stats if turn_stats is not None else APICallStats(),
        session=session_stats if session_stats is not None else APICallStats(),
        pricing={_normalize_role(k): v for k, v in pricing.items()},
    ).activate()


@contextmanager
def listen_stats_updates(callback: Callable[[], None]):
    """在当前异步上下文内订阅 API 调用与 Token 用量的实时更新。"""
    token = _STATS_LISTENER.set(callback)
    try:
        yield callback
    finally:
        _STATS_LISTENER.reset(token)


def _notify_stats_listener() -> None:
    callback = _STATS_LISTENER.get()
    if callback is None:
        return
    try:
        callback()
    except Exception:
        pass


def configure_pricing(pricing_map: Optional[Dict[str, Dict[str, Any]]]) -> None:
    _STATS_SCOPE.get().configure_pricing(pricing_map)


def get_stats() -> APICallStats:
    return _active_turn_stats()


def get_session_stats() -> APICallStats:
    return _active_session_stats()


def record_call(role: str = "unknown", tokens_estimate: int = 0):
    _active_turn_stats().record_call(role, tokens_estimate)
    _active_session_stats().record_call(role, tokens_estimate)
    _notify_stats_listener()


def record_usage(role: str, usage: Any):
    _active_turn_stats().record_usage(role, usage)
    _active_session_stats().record_usage(role, usage)
    _notify_stats_listener()


def reset_stats():
    """仅重置本轮统计，保留会话累计统计。"""
    _active_turn_stats().reset()


def reset_session_stats():
    """同时重置本轮与会话累计统计。"""
    _active_turn_stats().reset()
    _active_session_stats().reset()


def snapshot_session_stats() -> dict[str, Any]:
    """仅保存累计用量，恢复时按当前配置重新计算费用。"""
    session = _active_session_stats()
    return {
        "usage_by_role": {key: asdict(usage) for key, usage in session.usage_by_role.items()},
        "total_tokens_estimate": session.total_tokens_estimate,
    }


def restore_session_stats(snapshot: Any) -> None:
    """恢复会话累计用量，旧存档或无效记录从零开始，本轮统计始终清零。"""
    reset_session_stats()
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("usage_by_role"), dict):
        return
    session = _active_session_stats()
    for role, data in snapshot["usage_by_role"].items():
        if not isinstance(role, str) or not isinstance(data, dict):
            continue
        if not all(type(n) is int and 0 <= n < 2**63 for n in data.values()):
            continue
        try:
            usage = RoleUsage(**data)
        except TypeError:
            continue
        role_key = _normalize_role(role)
        session.usage_by_role[role_key] = usage
        session.calls_by_role[role_key] = usage.calls
        session.total_calls += usage.calls
        session.total_prompt_tokens += usage.prompt_tokens
        session.total_completion_tokens += usage.completion_tokens
        session.total_cached_tokens += usage.cached_tokens
        session.has_estimated |= usage.estimated_calls > 0
    estimate = snapshot.get("total_tokens_estimate")
    if type(estimate) is int and 0 <= estimate < 2**63:
        session.total_tokens_estimate = estimate
    else:
        session.total_tokens_estimate = (
            session.total_prompt_tokens + session.total_completion_tokens
        )


def get_combined_summary() -> str:
    """返回包含本轮与整次会话累计的统计摘要。"""
    turn_section = "【本轮】\n" + _active_turn_stats().get_summary()
    session_section = "【本会话累计】\n" + _active_session_stats().get_summary()
    return turn_section + "\n\n" + session_section
