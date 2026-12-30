"""
模型思考强度与自定义请求字段映射。
统一抽象档位与底层 OpenAI 兼容协议参数，支持内置预设、自定义字段路径和自定义强度值。
"""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field as dataclass_field
import json
import math
import re
from typing import Any, Optional

STANDARD_REASONING_LEVELS: tuple[str, ...] = ("off", "low", "medium", "high", "xhigh", "max")
INHERIT_REASONING_LEVEL = "default"

REASONING_LEVEL_LABELS: dict[str, str] = {
    "default": "默认",
    "off": "关闭",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "极高",
    "max": "最大",
}

REASONING_PRESET_IDS: tuple[str, ...] = (
    "auto",
    "reasoning_effort",
    "enable_thinking",
    "thinking_budget",
    "thinking_object",
    "none",
    "custom",
)

PROTECTED_REQUEST_KEYS: frozenset[str] = frozenset({
    "model",
    "messages",
    "tools",
    "tool_choice",
    "stream",
    "stream_options",
    "max_tokens",
    "max_completion_tokens",
    "n",
    "stop",
    "response_format",
    "timeout",
    "extra_headers",
    "extra_query",
})

# AsyncCompletions.create 无 **kwargs，只有 SDK 显式支持的思考键可直接放顶层，其余经 extra_body 合并到请求体顶层
_SDK_TOP_LEVEL_REASONING_KEYS: frozenset[str] = frozenset({"reasoning_effort"})


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"思考参数不支持非有限数值常量：{token}")


def _reject_non_finite_obj(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("思考参数数值不能为 NaN 或 Infinity。")
    if isinstance(value, dict):
        return {k: _reject_non_finite_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_reject_non_finite_obj(v) for v in value]
    return deepcopy(value)


def _split_top_level_commas(text: str) -> list[str]:
    """按顶层逗号拆分表达式，忽略引号及 `{}` / `[]` 嵌套内部的逗号。"""
    parts: list[str] = []
    start = 0
    brace_depth = 0
    bracket_depth = 0
    in_quote = False
    escaped = False
    for idx, ch in enumerate(text):
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = False
            continue
        if ch == '"':
            in_quote = True
        elif ch == "{":
            brace_depth += 1
        elif ch == "}" and brace_depth > 0:
            brace_depth -= 1
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
        elif ch == "," and brace_depth == 0 and bracket_depth == 0:
            parts.append(text[start:idx])
            start = idx + 1
    parts.append(text[start:])
    return parts

_FIELD_SEGMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_REASONING_EFFORT_OVERRIDE: ContextVar[Optional[str]] = ContextVar(
    "hydra_reasoning_effort_override", default=None
)

PRESET_SPECS: dict[str, dict[str, Any]] = {
    "auto": {
        "id": "auto",
        "label": "自动识别",
        "description": "按协议类型、接口地址与模型名自动推断思考参数格式",
        "field": "",
        "values": {},
    },
    "reasoning_effort": {
        "id": "reasoning_effort",
        "label": "reasoning_effort（顶层字段）",
        "description": "适用于 OpenAI、Azure、DeepSeek 及 Gemini 兼容接口",
        "field": "reasoning_effort",
        "values": {
            "off": "none",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "xhigh",
            "max": "max",
        },
    },
    "enable_thinking": {
        "id": "enable_thinking",
        "label": "enable_thinking（布尔开关）",
        "description": "适用于 Qwen、vLLM 及常见中转站的 extra_body.enable_thinking 开关",
        "field": "extra_body.enable_thinking",
        "values": {
            "off": False,
            "low": True,
            "medium": True,
            "high": True,
            "xhigh": True,
            "max": True,
        },
    },
    "thinking_budget": {
        "id": "thinking_budget",
        "label": "thinking_budget（开关 + 预算）",
        "description": "适用于阿里云百炼、硅基流动等支持 enable_thinking 与 thinking_budget 的接口",
        "field": "extra_body",
        "values": {
            "off": {"enable_thinking": False},
            "low": {"enable_thinking": True, "thinking_budget": 2048},
            "medium": {"enable_thinking": True, "thinking_budget": 8192},
            "high": {"enable_thinking": True, "thinking_budget": 16384},
            "xhigh": {"enable_thinking": True, "thinking_budget": 32768},
            "max": {"enable_thinking": True, "thinking_budget": 65536},
        },
    },
    "thinking_object": {
        "id": "thinking_object",
        "label": "thinking 对象（type + budget_tokens）",
        "description": "适用于智谱 GLM、豆包及 Anthropic 兼容网关",
        "field": "extra_body.thinking",
        "values": {
            "off": {"type": "disabled"},
            "low": {"type": "enabled", "budget_tokens": 2048},
            "medium": {"type": "enabled", "budget_tokens": 8192},
            "high": {"type": "enabled", "budget_tokens": 16384},
            "xhigh": {"type": "enabled", "budget_tokens": 32768},
            "max": {"type": "enabled", "budget_tokens": 65536},
        },
    },
    "none": {
        "id": "none",
        "label": "不支持思考（不发送参数）",
        "description": "纯非思考模型，任何档位都不会附加思考参数",
        "field": "",
        "values": {},
    },
    "custom": {
        "id": "custom",
        "label": "完全自定义字段",
        "description": "自定义顶层字段、点号嵌套路径或 extra_body 多键对象合并",
        "field": "extra_body",
        "values": {},
    },
}


@dataclass
class ReasoningProfile:
    """模型或内联角色上的思考协议与档位映射配置。"""
    preset: str = "auto"
    default_effort: Optional[str] = None
    field: Optional[str] = None
    values: dict[str, Any] = dataclass_field(default_factory=dict)

    def custom_level_names(self) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for key in self.values:
            name = str(key).strip()
            if not name or name.lower() in STANDARD_REASONING_LEVELS or name.lower() == INHERIT_REASONING_LEVEL:
                continue
            marker = name.lower()
            if marker not in seen:
                seen.add(marker)
                result.append(name)
        return result

    def is_default(self) -> bool:
        return (
            self.preset == "auto"
            and self.default_effort is None
            and not self.field
            and not self.values
        )


def get_reasoning_presets_meta() -> list[dict[str, Any]]:
    """返回前端与 CLI 展示用的预设元数据列表。"""
    return [deepcopy(PRESET_SPECS[pid]) for pid in REASONING_PRESET_IDS]


def get_reasoning_level_label(level: Optional[str]) -> str:
    if level is None or level == "" or str(level).lower() == INHERIT_REASONING_LEVEL:
        return REASONING_LEVEL_LABELS["default"]
    return REASONING_LEVEL_LABELS.get(str(level).lower(), str(level))


def normalize_reasoning_preset(raw: Any, *, strict: bool = False) -> str:
    if raw is None or raw == "":
        return "auto"
    if not isinstance(raw, str):
        if strict:
            raise ValueError("思考协议预设必须是字符串。")
        return "auto"
    cleaned = raw.strip().lower()
    if not cleaned:
        return "auto"
    if cleaned in REASONING_PRESET_IDS:
        return cleaned
    if strict:
        raise ValueError(
            f"不支持的思考协议预设：{raw}（可选：{', '.join(REASONING_PRESET_IDS)}）。"
        )
    return "auto"


def normalize_reasoning_effort(raw: Any, *, strict: bool = False) -> Optional[str]:
    """归一化思考强度；仅 None/空串/'default' 表示继承默认，保留 'auto' 等厂商取值。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        if strict:
            raise ValueError("思考强度不能为布尔值，请使用 off/low/medium/high/xhigh/max 或自定义字符串。")
        return None
    if isinstance(raw, float) and not math.isfinite(raw):
        if strict:
            raise ValueError("思考强度数值不能为 NaN 或 Infinity。")
        return None
    if isinstance(raw, (int, float)):
        raw = str(raw)
    if not isinstance(raw, str):
        if strict:
            raise ValueError("思考强度必须是字符串或数值。")
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() == INHERIT_REASONING_LEVEL:
        return None
    if len(cleaned) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        if strict:
            raise ValueError("思考强度长度不能超过 512 字符，且不能包含换行或控制字符。")
        return None
    lower = cleaned.lower()
    if lower in STANDARD_REASONING_LEVELS:
        return lower
    # 自定义默认强度和角色覆盖也会在构造请求时按 JSON 值解析。
    if cleaned[0] in "-0123456789[{":
        try:
            parse_reasoning_value(cleaned)
        except ValueError:
            if strict:
                raise
            return None
    return cleaned


def validate_reasoning_field(field_path: Optional[str], *, required: bool = False) -> Optional[str]:
    """校验自定义思考字段路径，禁止覆盖模型请求的核心协议键。"""
    if field_path is None:
        if required:
            raise ValueError("自定义协议预设必须指定字段路径（如 extra_body 或 extra_body.reasoning.effort）。")
        return None
    if not isinstance(field_path, str):
        raise ValueError("思考字段路径必须是字符串。")
    cleaned = field_path.strip()
    if not cleaned:
        if required:
            raise ValueError("自定义协议预设必须指定字段路径（如 extra_body 或 extra_body.reasoning.effort）。")
        return None
    parts = cleaned.split(".")
    if len(parts) > 6:
        raise ValueError("思考字段路径最多支持 6 层点号嵌套。")
    for seg in parts:
        if not _FIELD_SEGMENT_RE.match(seg):
            raise ValueError(f"思考字段路径包含非法片段：'{seg}'（仅允许字母、数字、下划线和短横线）。")
    if parts[0] in PROTECTED_REQUEST_KEYS:
        raise ValueError(f"自定义字段不能覆盖核心请求参数：{parts[0]}")
    return cleaned


def parse_reasoning_value(raw: Any) -> Any:
    """将表单或命令行传入的档位值解析为 bool/int/float/dict/list/str/None。"""
    if raw is None or isinstance(raw, (bool, int)):
        return raw
    if isinstance(raw, (float, dict, list)):
        return _reject_non_finite_obj(raw)
    if not isinstance(raw, str):
        return str(raw)
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError:
        return text
    except ValueError:
        # 单独的 NaN 等字样可作为厂商字符串，结构化参数内的非法数值须拒绝。
        if text in ("NaN", "Infinity", "-Infinity"):
            return text
        raise
    if parsed is None or isinstance(parsed, (bool, int, float, dict, list)):
        # JSON 数字指数溢出不经过 parse_constant，仍须递归校验。
        return _reject_non_finite_obj(parsed)
    return text


def parse_reasoning_values_map(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    """校验并归一化档位映射表；显式保留 None 值以表示该档位省略字段。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("思考档位映射必须是对象（键值对）。")
        return {}
    result: dict[str, Any] = {}
    if strict and len(raw) > 32:
        raise ValueError("思考档位映射最多支持 32 项。")
    for raw_key, raw_val in raw.items():
        if len(result) >= 32:
            break
        key = str(raw_key).strip()
        if not key:
            if strict:
                raise ValueError("思考档位名称不能为空。")
            continue
        lower = key.lower()
        if lower == INHERIT_REASONING_LEVEL:
            if strict:
                raise ValueError("'default' 为继承哨兵关键字，不能作为自定义档位名。")
            continue
        norm_key = lower if lower in STANDARD_REASONING_LEVELS else key
        result[norm_key] = parse_reasoning_value(raw_val)
    return result


def infer_reasoning_preset(
    provider: str,
    base_url: Optional[str],
    model_name: Optional[str],
) -> str:
    """按协议、地址与模型名自动推断思考参数预设。"""
    prov = (provider or "").strip().lower()
    url = (base_url or "").strip().lower()
    model = (model_name or "").strip().lower()
    if (
        prov in ("deepseek", "azure")
        or "api.deepseek.com" in url
        or "api.openai.com" in url
        or "generativelanguage.googleapis.com" in url
        or model.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6"))
    ):
        return "reasoning_effort"
    if "open.bigmodel.cn" in url or "volces.com" in url or "ark.cn-" in url:
        return "thinking_object"
    return "enable_thinking"


def _set_nested(target: dict[str, Any], path_parts: list[str], value: Any) -> None:
    cursor = target
    for key in path_parts[:-1]:
        existing = cursor.get(key)
        if not isinstance(existing, dict):
            existing = {}
            cursor[key] = existing
        cursor = existing
    cursor[path_parts[-1]] = deepcopy(value)


def _lookup_value_override(values: dict[str, Any], effort: str) -> tuple[bool, Any]:
    if effort in values:
        return True, values[effort]
    target = effort.lower()
    for key, val in values.items():
        if key.lower() == target:
            return True, val
    return False, None


def resolve_reasoning_injection(
    profile: ReasoningProfile,
    effort: Optional[str],
    *,
    provider: str,
    base_url: str,
    model_name: str,
    fallback_effort: Optional[str] = "high",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """计算本次请求应注入的顶层参数、extra_body 字典及降级跟踪元数据。"""
    effective_preset = (
        infer_reasoning_preset(provider, base_url, model_name)
        if profile.preset == "auto"
        else normalize_reasoning_preset(profile.preset)
    )
    meta: dict[str, Any] = {
        "effective_preset": effective_preset,
        "effective_effort": None,
        "field": "",
        "top_keys": [],
        "extra_keys": [],
        "omitted": False,
    }
    if effective_preset == "none":
        meta["omitted"] = True
        return {}, {}, meta

    norm_effort = normalize_reasoning_effort(effort)
    effective_effort = (
        norm_effort
        if norm_effort is not None
        else (
            normalize_reasoning_effort(profile.default_effort)
            if profile.default_effort is not None
            else normalize_reasoning_effort(fallback_effort)
        )
    )
    if effective_effort is None:
        meta["omitted"] = True
        return {}, {}, meta

    meta["effective_effort"] = effective_effort
    spec = PRESET_SPECS[effective_preset]
    raw_field = (profile.field or "").strip() or spec["field"]
    try:
        effective_field = validate_reasoning_field(raw_field, required=False)
    except ValueError:
        effective_field = None
    if not effective_field:
        meta["omitted"] = True
        return {}, {}, meta
    meta["field"] = effective_field

    found, value = _lookup_value_override(profile.values, effective_effort)
    if found:
        if value is None:
            meta["omitted"] = True
            return {}, {}, meta
    else:
        preset_values = spec["values"]
        preset_key = effective_effort.lower()
        if preset_key in preset_values:
            value = deepcopy(preset_values[preset_key])
        else:
            parsed = parse_reasoning_value(effective_effort)
            if (
                effective_preset == "thinking_budget"
                and effective_field == "extra_body"
                and isinstance(parsed, int)
                and not isinstance(parsed, bool)
            ):
                value = {"enable_thinking": True, "thinking_budget": parsed}
            elif (
                effective_preset == "thinking_object"
                and effective_field == "extra_body.thinking"
                and isinstance(parsed, int)
                and not isinstance(parsed, bool)
            ):
                value = {"type": "enabled", "budget_tokens": parsed}
            else:
                value = parsed

    if value is None:
        meta["omitted"] = True
        return {}, {}, meta

    top_level: dict[str, Any] = {}
    extra_body: dict[str, Any] = {}

    if effective_field == "extra_body":
        if not isinstance(value, dict):
            meta["omitted"] = True
            return {}, {}, meta
        for k, v in value.items():
            key = str(k).strip()
            if not key or key == "extra_body" or key in PROTECTED_REQUEST_KEYS:
                continue
            extra_body[key] = deepcopy(v)
        meta["extra_keys"] = list(extra_body.keys())
        return top_level, extra_body, meta

    parts = effective_field.split(".")
    if parts[0] == "extra_body":
        _set_nested(extra_body, parts[1:], value)
        meta["extra_keys"] = [parts[1]]
        return top_level, extra_body, meta

    if parts[0] in PROTECTED_REQUEST_KEYS:
        meta["omitted"] = True
        return {}, {}, meta
    if len(parts) == 1 and parts[0] in _SDK_TOP_LEVEL_REASONING_KEYS:
        top_level[parts[0]] = deepcopy(value)
        meta["top_keys"] = [parts[0]]
        return top_level, extra_body, meta
    _set_nested(extra_body, parts, value)
    meta["extra_keys"] = [parts[0]]
    return top_level, extra_body, meta


def preview_reasoning_payload(
    profile: ReasoningProfile,
    effort: Optional[str],
    *,
    provider: str,
    base_url: str,
    model_name: str,
    fallback_effort: Optional[str] = None,
) -> dict[str, Any]:
    """生成用于 CLI 与 Web 展示的请求参数预览字典。"""
    top_level, extra_body, _ = resolve_reasoning_injection(
        profile,
        effort,
        provider=provider,
        base_url=base_url,
        model_name=model_name,
        fallback_effort=fallback_effort,
    )
    preview = dict(top_level)
    if extra_body:
        preview["extra_body"] = extra_body
    return preview


def parse_cli_think_spec(
    spec: str,
    valid_roles: tuple[str, ...],
) -> tuple[bool, Optional[str], dict[str, Optional[str]]]:
    """解析 `--think` 或 `/think` 的单值、JSON 或逗号分隔 `role=level` 表达式。"""
    cleaned = (spec or "").strip()
    if not cleaned:
        raise ValueError("思考强度参数不能为空。")

    # 整体是 JSON 对象时直接视为统一自定义值，避免内部逗号被拆分
    if cleaned.startswith("{"):
        try:
            json.loads(cleaned, parse_constant=_reject_json_constant)
            return True, normalize_reasoning_effort(cleaned, strict=True), {}
        except ValueError as exc:
            raise ValueError(f"无效的 JSON 思考强度参数：{exc}")

    has_global = False
    global_effort: Optional[str] = None
    role_overrides: dict[str, Optional[str]] = {}
    valid_set = {r.lower() for r in valid_roles}

    for token in _split_top_level_commas(cleaned):
        part = token.strip()
        if not part:
            raise ValueError(f"思考强度表达式包含空项：{spec}")
        if "=" in part:
            role_raw, val_raw = part.split("=", 1)
            role_key = role_raw.strip().lower()
            if role_key not in valid_set:
                raise ValueError(
                    f"无效的角色名 '{role_raw.strip()}'（可选：{', '.join(valid_roles)}）。"
                )
            if not val_raw.strip():
                raise ValueError(f"角色 '{role_key}' 的思考强度不能为空。")
            role_overrides[role_key] = normalize_reasoning_effort(val_raw, strict=True)
        else:
            has_global = True
            global_effort = normalize_reasoning_effort(part, strict=True)
    return has_global, global_effort, role_overrides


@contextmanager
def use_reasoning_effort_override(effort: Optional[str]):
    """在当前异步上下文内临时覆盖思考强度（用于路由分类与对话压缩等辅助调用）。"""
    token = _REASONING_EFFORT_OVERRIDE.set(normalize_reasoning_effort(effort))
    try:
        yield
    finally:
        _REASONING_EFFORT_OVERRIDE.reset(token)


def get_reasoning_effort_override() -> Optional[str]:
    return _REASONING_EFFORT_OVERRIDE.get()
