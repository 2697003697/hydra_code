"""
Hydra Code 配置管理。
支持通过 ~/.hydra-code 配置文件管理 API 密钥、模型库和角色映射。
"""

import math
import os
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

from .credentials import credential_store, is_valid_secret_ref
from .reasoning import (
    INHERIT_REASONING_LEVEL,
    ReasoningProfile,
    normalize_reasoning_effort,
    normalize_reasoning_preset,
    parse_reasoning_values_map,
    preview_reasoning_payload,
    validate_reasoning_field,
)


def _parse_bool(value: Any, default: bool) -> bool:
    """安全解析布尔配置值。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "yes", "y", "1", "on"):
            return True
        if normalized in ("false", "no", "n", "0", "off"):
            return False
    return default


def _parse_positive_int(value: Any, default: int) -> int:
    """安全解析正整数配置值。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _parse_optional_positive_int(value: Any) -> Optional[int]:
    """安全解析可选的正整数配置值。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _parse_non_negative_int(value: Any, default: int = 0) -> int:
    """安全解析非负整数配置值（0 表示不设固定硬上限）。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _parse_temperature(value: Any, default: float = 0.0) -> float:
    """安全解析温度参数，限定在 [0.0, 2.0]。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed) or not (0.0 <= parsed <= 2.0):
        return default
    return parsed


def _parse_optional_non_negative_float(value: Any) -> Optional[float]:
    """安全解析可选的非负浮点数配置值（用于模型单价）。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def _parse_optional_positive_float(value: Any) -> Optional[float]:
    """安全解析可选的正浮点数配置值（用于请求超时时间）。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0.0:
        return None
    return parsed


@dataclass
class RoleConfig:
    """角色配置。"""
    role: str
    provider: str = "openai"
    api_key_ref: Optional[str] = None
    base_url: Optional[str] = None
    model_name: Optional[str] = None
    max_tokens: Optional[int] = None
    # 引用 models 中定义的模型配置名称
    use_model: Optional[str] = None
    input_price_per_1m: Optional[float] = None
    output_price_per_1m: Optional[float] = None
    cached_price_per_1m: Optional[float] = None
    currency: str = "USD"
    request_timeout: Optional[float] = None
    context_window: Optional[int] = None
    api_version: Optional[str] = None
    reasoning_effort: Optional[str] = None
    reasoning_preset: str = "auto"
    reasoning_field: Optional[str] = None
    reasoning_values: dict[str, Any] = field(default_factory=dict)
    allow_insecure_http: bool = False


@dataclass
class ModelProfile:
    """可复用的模型配置项。"""
    name: str
    provider: str = "openai"
    api_key_ref: Optional[str] = None
    base_url: Optional[str] = None
    model_name: Optional[str] = None
    max_tokens: Optional[int] = None
    description: Optional[str] = None
    input_price_per_1m: Optional[float] = None
    output_price_per_1m: Optional[float] = None
    cached_price_per_1m: Optional[float] = None
    currency: str = "USD"
    request_timeout: Optional[float] = None
    context_window: Optional[int] = None
    api_version: Optional[str] = None
    reasoning_preset: str = "auto"
    reasoning_effort: Optional[str] = None
    reasoning_field: Optional[str] = None
    reasoning_values: dict[str, Any] = field(default_factory=dict)
    allow_insecure_http: bool = False


VALID_ROLES: tuple[str, ...] = ("fast", "pro", "sonnet", "opus")
SUPPORTED_PROVIDERS: tuple[str, ...] = ("openai", "openai-compatible", "azure", "deepseek")


def infer_context_window(model_name: Optional[str]) -> int:
    """按常见模型命名推断默认上下文窗口（Token）；未知模型保守按 32k 处理。"""
    name = (model_name or "").strip().lower()
    if not name:
        return 32_768
    if any(k in name for k in ("gemini-2.5", "gemini-2", "gemini-1.5")):
        return 1_000_000
    if any(k in name for k in ("claude-4", "claude-3", "claude-sonnet", "claude-opus", "claude-haiku", "gpt-4.1", "gpt-5")):
        return 200_000
    if any(k in name for k in (
        "gpt-4o", "gpt-4-turbo", "o1", "o3", "o4", "deepseek", "qwen", "glm-4",
        "kimi", "moonshot", "step-", "minimax", "doubao",
        "llama-3.1", "llama-3.2", "llama-3.3", "mistral-large",
    )):
        return 128_000
    if any(k in name for k in ("gpt-4-32k", "mixtral")):
        return 32_768
    if "gpt-3.5" in name:
        return 16_384
    if "gpt-4" in name:
        return 8_192
    return 32_768


@dataclass
class Config:
    """全局配置对象。"""
    role_configs: dict[str, RoleConfig] = field(default_factory=dict)
    models: dict[str, ModelProfile] = field(default_factory=dict)
    default_work_mode: str = "fast"
    max_tokens: int = 4096
    temperature: float = 0.0
    working_directory: Optional[str] = None
    auto_approve: bool = False
    single_model_mode: bool = True
    # 0 表示交互模式不设固定轮数硬上限（依赖环路检测），非交互模式默认 50 轮；正整数为显式硬上限
    max_turns: int = 0
    request_timeout: Optional[float] = None
    auto_compact: bool = True
    # 修改源码文件后未跑验证命令时，单模型与 Auto 简单路径最多自动提醒一次
    verify_after_edit: bool = True
    # 全局默认思考强度；None 表示不全局指定（继承模型或角色配置）
    default_reasoning_effort: Optional[str] = "high"

    def __post_init__(self):
        # 确保四大核心角色项都存在，并丢弃未受支持的旧角色键
        default_configs = self._get_default_role_configs()
        filtered = {
            role: cfg for role, cfg in self.role_configs.items()
            if role in VALID_ROLES
        }
        for role, config in default_configs.items():
            if role not in filtered:
                filtered[role] = config
        self.role_configs = filtered

        if not self.default_work_mode:
            self.default_work_mode = "fast"

    def _get_default_role_configs(self) -> dict[str, RoleConfig]:
        return {role: RoleConfig(role=role) for role in VALID_ROLES}

    def bind_role_model(self, role: str, model_name: Optional[str]) -> None:
        """相同绑定保留角色覆盖值。切换模型时仅继承角色的思考强度。"""
        current = self.role_configs[role]
        if current.use_model == model_name:
            return
        if model_name is not None and model_name not in self.models:
            raise ValueError(f"未找到模型 '{model_name}'。")
        self.role_configs[role] = RoleConfig(
            role=role, use_model=model_name, reasoning_effort=current.reasoning_effort
        )

    def get_role_config(
        self, role: str
    ) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[int]]:
        """返回角色对应的 (api_key, base_url, model_name, provider, max_tokens)。"""
        role_key = role.lower()
        config = self.role_configs.get(role_key)

        if not config:
            return None, None, None, None, None

        # 如果引用了模型库条目，则优先从 models 中解析
        if config.use_model:
            model = self.models.get(config.use_model)
            if model:
                return (
                    credential_store.get_secret(model.api_key_ref),
                    model.base_url,
                    model.model_name,
                    model.provider,
                    # 角色级 max_tokens 优先覆盖模型默认值
                    config.max_tokens or model.max_tokens,
                )
            return None, None, None, None, None

        return (
            credential_store.get_secret(config.api_key_ref),
            config.base_url,
            config.model_name,
            config.provider,
            config.max_tokens,
        )

    def get_model_secret_info(self, model_name: str) -> dict[str, Any]:
        """返回指定模型的脱敏凭据状态。"""
        model = self.models.get(model_name)
        if not model:
            return {"configured": False, "ref": "", "source": "none", "hint": ""}
        return credential_store.describe_ref(model.api_key_ref)

    def get_role_secret_info(self, role: str) -> dict[str, Any]:
        """返回指定角色的脱敏凭据状态。"""
        cfg = self.role_configs.get(role.lower())
        if not cfg:
            return {"configured": False, "ref": "", "source": "none", "hint": ""}
        if cfg.use_model:
            return self.get_model_secret_info(cfg.use_model)
        return credential_store.describe_ref(cfg.api_key_ref)

    def get_role_description(self, role: str) -> str:
        """获取角色关联模型的描述文本。"""
        config = self.role_configs.get(role.lower())
        if config and config.use_model:
            model = self.models.get(config.use_model)
            if model and model.description:
                return model.description
        return ""

    def get_role_pricing(self, role: str) -> Optional[dict[str, Any]]:
        """返回角色对应的每百万 Token 单价配置；未配置时返回 None。"""
        cfg = self.role_configs.get(role.lower())
        if not cfg:
            return None
        source: Any = self.models.get(cfg.use_model) if cfg.use_model else cfg
        if source is None:
            return None
        if source.input_price_per_1m is None and source.output_price_per_1m is None:
            return None
        return {
            "input_price_per_1m": source.input_price_per_1m or 0.0,
            "output_price_per_1m": source.output_price_per_1m or 0.0,
            "cached_price_per_1m": source.cached_price_per_1m,
            "currency": (source.currency or "USD").strip() or "USD",
        }

    def get_all_role_pricing(self) -> dict[str, dict[str, Any]]:
        """返回所有已配置单价的角色映射。"""
        result: dict[str, dict[str, Any]] = {}
        for role in VALID_ROLES:
            pricing = self.get_role_pricing(role)
            if pricing is not None:
                result[role] = pricing
        return result

    def has_role_configured(self, role: str) -> bool:
        """判断指定角色是否具备完整的 API 配置与可解析凭据。"""
        api_key, base_url, model_name, _, _ = self.get_role_config(role)
        return bool(api_key and base_url and model_name)

    def get_role_timeout(self, role: str) -> float:
        """按 角色 -> 模型库 -> 全局 -> 默认 120s 解析请求超时秒数。"""
        cfg = self.role_configs.get(role.lower())
        if cfg:
            if cfg.request_timeout is not None and cfg.request_timeout > 0:
                return float(cfg.request_timeout)
            if cfg.use_model:
                model = self.models.get(cfg.use_model)
                if model and model.request_timeout is not None and model.request_timeout > 0:
                    return float(model.request_timeout)
        if self.request_timeout is not None and self.request_timeout > 0:
            return float(self.request_timeout)
        return 120.0

    def get_role_context_window(self, role: str) -> int:
        """按 角色 -> 模型库 -> 模型名推断 解析上下文窗口 Token 数。"""
        cfg = self.role_configs.get(role.lower())
        model_name: Optional[str] = None
        if cfg:
            if cfg.context_window is not None and cfg.context_window > 0:
                return int(cfg.context_window)
            if cfg.use_model:
                model = self.models.get(cfg.use_model)
                if model:
                    if model.context_window is not None and model.context_window > 0:
                        return int(model.context_window)
                    model_name = model.model_name
            else:
                model_name = cfg.model_name
        return infer_context_window(model_name)

    def get_role_api_version(self, role: str) -> Optional[str]:
        """按 角色 -> 模型库 解析 Azure api_version。"""
        cfg = self.role_configs.get(role.lower())
        if not cfg:
            return None
        if cfg.api_version and cfg.api_version.strip():
            return cfg.api_version.strip()
        if cfg.use_model:
            model = self.models.get(cfg.use_model)
            if model and model.api_version and model.api_version.strip():
                return model.api_version.strip()
        return None

    def get_role_allow_insecure_http(self, role: str) -> bool:
        """解析角色是否显式允许非本机明文 HTTP 模型接口。"""
        cfg = self.role_configs.get(role.lower())
        if not cfg:
            return False
        if cfg.use_model:
            model = self.models.get(cfg.use_model)
            if model:
                return bool(model.allow_insecure_http or cfg.allow_insecure_http)
        return bool(cfg.allow_insecure_http)

    def get_model_reasoning_profile(self, model_name: str) -> ReasoningProfile:
        model = self.models.get(model_name)
        if not model:
            return ReasoningProfile()
        return ReasoningProfile(
            preset=normalize_reasoning_preset(model.reasoning_preset),
            default_effort=normalize_reasoning_effort(model.reasoning_effort),
            field=model.reasoning_field,
            values=dict(model.reasoning_values or {}),
        )

    def get_role_reasoning_profile(self, role: str) -> ReasoningProfile:
        """优先读取绑定模型的思考协议配置，内联角色则使用自身字段。"""
        cfg = self.role_configs.get(role.lower())
        if not cfg:
            return ReasoningProfile()
        if cfg.use_model:
            model = self.models.get(cfg.use_model)
            if model:
                return ReasoningProfile(
                    preset=normalize_reasoning_preset(model.reasoning_preset),
                    default_effort=normalize_reasoning_effort(model.reasoning_effort),
                    field=model.reasoning_field,
                    values=dict(model.reasoning_values or {}),
                )
            return ReasoningProfile()
        return ReasoningProfile(
            preset=normalize_reasoning_preset(cfg.reasoning_preset),
            default_effort=normalize_reasoning_effort(cfg.reasoning_effort),
            field=cfg.reasoning_field,
            values=dict(cfg.reasoning_values or {}),
        )

    def get_all_custom_reasoning_levels(self) -> list[str]:
        """汇总模型库中定义的全部自定义思考强度名称。"""
        result: list[str] = []
        seen: set[str] = set()
        for model in self.models.values():
            profile = self.get_model_reasoning_profile(model.name)
            for name in profile.custom_level_names():
                key = name.lower()
                if key not in seen:
                    seen.add(key)
                    result.append(name)
        for cfg in self.role_configs.values():
            if not cfg.use_model:
                profile = self.get_role_reasoning_profile(cfg.role)
                for name in profile.custom_level_names():
                    key = name.lower()
                    if key not in seen:
                        seen.add(key)
                        result.append(name)
        return result

    def resolve_role_reasoning_state(
        self,
        role: str,
        *,
        session_effort: Optional[str] = None,
        session_role_efforts: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        """按 会话角色 > 会话统一 > 角色默认 > 模型默认 > 全局默认 解析角色思考状态。"""
        from .reasoning import PRESET_SPECS, infer_reasoning_preset

        role_key = role.lower()
        cfg = self.role_configs.get(role_key)
        model_ref = (cfg.use_model or "") if cfg else ""
        model = self.models.get(model_ref) if model_ref else None
        _, base_url, model_name, provider, _ = self.get_role_config(role_key)
        profile = self.get_role_reasoning_profile(role_key)
        effective_preset = (
            infer_reasoning_preset(provider or "openai", base_url, model_name)
            if profile.preset == "auto"
            else profile.preset
        )
        supported = effective_preset != "none"

        norm_session_role = None
        if session_role_efforts and role_key in session_role_efforts:
            norm_session_role = normalize_reasoning_effort(session_role_efforts.get(role_key))
        norm_session = normalize_reasoning_effort(session_effort)
        role_default = normalize_reasoning_effort(cfg.reasoning_effort) if cfg else None
        model_default = normalize_reasoning_effort(model.reasoning_effort) if model else None
        global_default = normalize_reasoning_effort(self.default_reasoning_effort)

        if norm_session_role is not None:
            effective_effort = norm_session_role
            source = "session_role"
        elif norm_session is not None:
            effective_effort = norm_session
            source = "session"
        elif role_default is not None:
            effective_effort = role_default
            source = "role"
        elif model_default is not None:
            effective_effort = model_default
            source = "model"
        elif global_default is not None:
            effective_effort = global_default
            source = "global"
        else:
            effective_effort = None
            source = "none"

        preview = preview_reasoning_payload(
            profile,
            effective_effort,
            provider=provider or "openai",
            base_url=base_url or "",
            model_name=model_name or "",
            fallback_effort=None,
        )
        spec_field = PRESET_SPECS[effective_preset]["field"] if effective_preset in PRESET_SPECS else ""
        return {
            "role": role_key,
            "model_ref": model_ref,
            "model_name": model_name or "",
            "preset": profile.preset,
            "effective_preset": effective_preset,
            "field": profile.field or spec_field,
            "supported": supported,
            "effective_effort": effective_effort,
            "source": source,
            "session_override": norm_session_role,
            "role_default": role_default,
            "model_default": model_default,
            "custom_levels": profile.custom_level_names(),
            "preview_payload": preview,
        }

    def get_configured_roles(self) -> list[str]:
        """返回所有已完成配置的角色名称列表。"""
        return [role for role in self.role_configs.keys() if self.has_role_configured(role)]


CONFIG_FILE_NAME = ".hydra-code"


def get_config_path() -> Path:
    """返回配置文件路径（支持 HYDRA_HOME 覆盖，默认位于 ~/.hydra-code）。"""
    override = os.environ.get("HYDRA_HOME", "").strip()
    base = Path(override).expanduser() if override else Path.home()
    return base / CONFIG_FILE_NAME


def _apply_private_file_permissions(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_config_with_error() -> tuple[Config, Optional[str]]:
    """从配置文件加载配置并同时返回错误信息（不抛 traceback）。"""
    config_path = get_config_path()
    if not config_path.exists():
        return Config(), None

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except (OSError, UnicodeError, yaml.YAMLError) as e:
        return Config(), f"配置文件读取或解析失败（{config_path}）：{e}"

    try:
        return parse_config(data), None
    except (ValueError, TypeError) as exc:
        return Config(), f"配置文件内容无效（{config_path}）：{exc}"


def load_config() -> Config:
    """从配置文件加载配置；文件不存在或解析失败时返回默认配置。"""
    config, err = load_config_with_error()
    if err:
        print(f"{err}，将使用默认配置。", file=sys.stderr)
    return config


def _parse_optional_reasoning_field(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    try:
        return validate_reasoning_field(raw, required=False)
    except ValueError:
        return None


def _normalize_yaml_reasoning_effort(raw: Any) -> Optional[str]:
    # YAML 1.1 会将未加引号的 `off` 解析为布尔值 False
    if raw is False:
        return "off"
    return normalize_reasoning_effort(raw)


def _normalize_yaml_reasoning_values(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    normalized = {("off" if k is False else k): v for k, v in raw.items()}
    return parse_reasoning_values_map(normalized)


def parse_config(data: dict) -> Config:
    """将 YAML 字典解析并校验为 Config 对象。"""
    if not isinstance(data, dict):
        return Config()

    models: dict[str, ModelProfile] = {}
    raw_models = data.get("models")
    if isinstance(raw_models, dict):
        for name, model_data in raw_models.items():
            if not isinstance(model_data, dict):
                continue
            raw_ref = model_data.get("api_key_ref")
            api_key_ref = raw_ref.strip() if is_valid_secret_ref(raw_ref) else None
            models[str(name)] = ModelProfile(
                name=str(name),
                provider=str(model_data.get("provider") or "openai"),
                api_key_ref=api_key_ref,
                base_url=model_data.get("base_url"),
                model_name=model_data.get("model_name"),
                max_tokens=_parse_optional_positive_int(model_data.get("max_tokens")),
                description=model_data.get("description"),
                input_price_per_1m=_parse_optional_non_negative_float(model_data.get("input_price_per_1m")),
                output_price_per_1m=_parse_optional_non_negative_float(model_data.get("output_price_per_1m")),
                cached_price_per_1m=_parse_optional_non_negative_float(model_data.get("cached_price_per_1m")),
                currency=str(model_data.get("currency") or "USD").strip() or "USD",
                request_timeout=_parse_optional_positive_float(model_data.get("request_timeout")),
                context_window=_parse_optional_positive_int(model_data.get("context_window")),
                api_version=(
                    str(model_data.get("api_version")).strip() or None
                    if isinstance(model_data.get("api_version"), str)
                    else None
                ),
                reasoning_preset=normalize_reasoning_preset(model_data.get("reasoning_preset")),
                reasoning_effort=_normalize_yaml_reasoning_effort(model_data.get("reasoning_effort")),
                reasoning_field=_parse_optional_reasoning_field(model_data.get("reasoning_field")),
                reasoning_values=_normalize_yaml_reasoning_values(model_data.get("reasoning_values")),
                allow_insecure_http=_parse_bool(model_data.get("allow_insecure_http"), False),
            )

    role_configs: dict[str, RoleConfig] = {}
    raw_roles = data.get("roles")
    if isinstance(raw_roles, dict):
        for role_name, role_data in raw_roles.items():
            role_key = str(role_name).lower()
            if role_key not in VALID_ROLES:
                continue
            if isinstance(role_data, str):
                # 简写格式：角色名: 模型库名称
                role_configs[role_key] = RoleConfig(
                    role=role_key,
                    use_model=role_data.strip() or None,
                )
            elif isinstance(role_data, dict):
                raw_ref = role_data.get("api_key_ref")
                api_key_ref = raw_ref.strip() if is_valid_secret_ref(raw_ref) else None
                raw_use_model = role_data.get("use_model")
                use_model = raw_use_model.strip() or None if isinstance(raw_use_model, str) else None
                role_configs[role_key] = RoleConfig(
                    role=role_key,
                    use_model=use_model,
                    provider=str(role_data.get("provider") or "openai"),
                    api_key_ref=api_key_ref,
                    base_url=role_data.get("base_url"),
                    model_name=role_data.get("model_name"),
                    max_tokens=_parse_optional_positive_int(role_data.get("max_tokens")),
                    input_price_per_1m=_parse_optional_non_negative_float(role_data.get("input_price_per_1m")),
                    output_price_per_1m=_parse_optional_non_negative_float(role_data.get("output_price_per_1m")),
                    cached_price_per_1m=_parse_optional_non_negative_float(role_data.get("cached_price_per_1m")),
                    currency=str(role_data.get("currency") or "USD").strip() or "USD",
                    request_timeout=_parse_optional_positive_float(role_data.get("request_timeout")),
                    context_window=_parse_optional_positive_int(role_data.get("context_window")),
                    api_version=(
                        str(role_data.get("api_version")).strip() or None
                        if isinstance(role_data.get("api_version"), str)
                        else None
                    ),
                    reasoning_effort=_normalize_yaml_reasoning_effort(role_data.get("reasoning_effort")),
                    reasoning_preset=normalize_reasoning_preset(role_data.get("reasoning_preset")),
                    reasoning_field=_parse_optional_reasoning_field(role_data.get("reasoning_field")),
                    reasoning_values=_normalize_yaml_reasoning_values(role_data.get("reasoning_values")),
                    allow_insecure_http=_parse_bool(role_data.get("allow_insecure_http"), False),
                )

    raw_mode = data.get("default_work_mode") or "fast"
    default_work_mode = str(raw_mode).strip().lower() or "fast"
    raw_dir = data.get("working_directory")
    working_directory = str(raw_dir).strip() if isinstance(raw_dir, str) and raw_dir.strip() else None
    if "default_reasoning_effort" in data:
        default_reasoning_effort = _normalize_yaml_reasoning_effort(data.get("default_reasoning_effort"))
    else:
        default_reasoning_effort = "high"

    return Config(
        default_work_mode=default_work_mode,
        role_configs=role_configs,
        models=models,
        max_tokens=_parse_positive_int(data.get("max_tokens"), 4096),
        temperature=_parse_temperature(data.get("temperature"), 0.0),
        working_directory=working_directory,
        auto_approve=_parse_bool(data.get("auto_approve"), False),
        single_model_mode=_parse_bool(data.get("single_model_mode"), True),
        max_turns=_parse_non_negative_int(data.get("max_turns"), 0),
        request_timeout=_parse_optional_positive_float(data.get("request_timeout")),
        auto_compact=_parse_bool(data.get("auto_compact"), True),
        verify_after_edit=_parse_bool(data.get("verify_after_edit"), True),
        default_reasoning_effort=default_reasoning_effort,
    )


def save_config(config: Config) -> None:
    """将配置写回磁盘，跳过未填写任何字段的空角色。"""
    config_path = get_config_path()

    data: dict[str, Any] = {
        "default_work_mode": config.default_work_mode,
        "max_tokens": config.max_tokens,
        "temperature": config.temperature,
        "auto_approve": config.auto_approve,
        "single_model_mode": config.single_model_mode,
        "roles": {},
    }

    if config.working_directory:
        data["working_directory"] = config.working_directory
    if config.max_turns > 0:
        data["max_turns"] = config.max_turns
    if config.request_timeout is not None and config.request_timeout > 0:
        data["request_timeout"] = config.request_timeout
    if not config.auto_compact:
        data["auto_compact"] = False
    if not config.verify_after_edit:
        data["verify_after_edit"] = False
    if config.default_reasoning_effort is None:
        data["default_reasoning_effort"] = INHERIT_REASONING_LEVEL
    elif config.default_reasoning_effort != "high":
        data["default_reasoning_effort"] = config.default_reasoning_effort

    if config.models:
        data["models"] = {}
        for name, model in config.models.items():
            model_data: dict[str, Any] = {
                "provider": model.provider,
                "base_url": model.base_url,
                "model_name": model.model_name,
            }
            if model.api_key_ref and is_valid_secret_ref(model.api_key_ref):
                model_data["api_key_ref"] = model.api_key_ref.strip()
            if model.max_tokens:
                model_data["max_tokens"] = model.max_tokens
            if model.description:
                model_data["description"] = model.description
            if model.input_price_per_1m is not None:
                model_data["input_price_per_1m"] = model.input_price_per_1m
            if model.output_price_per_1m is not None:
                model_data["output_price_per_1m"] = model.output_price_per_1m
            if model.cached_price_per_1m is not None:
                model_data["cached_price_per_1m"] = model.cached_price_per_1m
            if (
                model.input_price_per_1m is not None
                or model.output_price_per_1m is not None
                or model.cached_price_per_1m is not None
            ):
                model_data["currency"] = (model.currency or "USD").strip() or "USD"
            if model.request_timeout is not None and model.request_timeout > 0:
                model_data["request_timeout"] = model.request_timeout
            if model.context_window is not None and model.context_window > 0:
                model_data["context_window"] = model.context_window
            if model.api_version:
                model_data["api_version"] = model.api_version
            if model.reasoning_preset and model.reasoning_preset != "auto":
                model_data["reasoning_preset"] = model.reasoning_preset
            if model.reasoning_effort:
                model_data["reasoning_effort"] = model.reasoning_effort
            if model.reasoning_field:
                model_data["reasoning_field"] = model.reasoning_field
            if model.reasoning_values:
                model_data["reasoning_values"] = dict(model.reasoning_values)
            if model.allow_insecure_http:
                model_data["allow_insecure_http"] = True
            data["models"][name] = model_data

    for role_name, role_config in config.role_configs.items():
        if role_name not in VALID_ROLES:
            continue
        if role_config.use_model:
            has_overrides = bool(
                role_config.reasoning_effort
                or role_config.max_tokens
                or (role_config.request_timeout is not None and role_config.request_timeout > 0)
                or (role_config.context_window is not None and role_config.context_window > 0)
                or role_config.api_version
            )
            if not has_overrides:
                data["roles"][role_name] = role_config.use_model
            else:
                role_data = {"use_model": role_config.use_model}
                if role_config.max_tokens:
                    role_data["max_tokens"] = role_config.max_tokens
                if role_config.request_timeout is not None and role_config.request_timeout > 0:
                    role_data["request_timeout"] = role_config.request_timeout
                if role_config.context_window is not None and role_config.context_window > 0:
                    role_data["context_window"] = role_config.context_window
                if role_config.api_version:
                    role_data["api_version"] = role_config.api_version
                if role_config.reasoning_effort:
                    role_data["reasoning_effort"] = role_config.reasoning_effort
                if role_config.allow_insecure_http:
                    role_data["allow_insecure_http"] = True
                data["roles"][role_name] = role_data
        else:
            role_data: dict[str, Any] = {}
            if role_config.api_key_ref and is_valid_secret_ref(role_config.api_key_ref):
                role_data["api_key_ref"] = role_config.api_key_ref.strip()
            if role_config.base_url:
                role_data["base_url"] = role_config.base_url
            if role_config.model_name:
                role_data["model_name"] = role_config.model_name
            if role_config.max_tokens:
                role_data["max_tokens"] = role_config.max_tokens
            if role_config.input_price_per_1m is not None:
                role_data["input_price_per_1m"] = role_config.input_price_per_1m
            if role_config.output_price_per_1m is not None:
                role_data["output_price_per_1m"] = role_config.output_price_per_1m
            if role_config.cached_price_per_1m is not None:
                role_data["cached_price_per_1m"] = role_config.cached_price_per_1m
            if (
                role_config.input_price_per_1m is not None
                or role_config.output_price_per_1m is not None
                or role_config.cached_price_per_1m is not None
            ):
                role_data["currency"] = (role_config.currency or "USD").strip() or "USD"
            if role_config.request_timeout is not None and role_config.request_timeout > 0:
                role_data["request_timeout"] = role_config.request_timeout
            if role_config.context_window is not None and role_config.context_window > 0:
                role_data["context_window"] = role_config.context_window
            if role_config.api_version:
                role_data["api_version"] = role_config.api_version
            if role_config.reasoning_preset and role_config.reasoning_preset != "auto":
                role_data["reasoning_preset"] = role_config.reasoning_preset
            if role_config.reasoning_effort:
                role_data["reasoning_effort"] = role_config.reasoning_effort
            if role_config.reasoning_field:
                role_data["reasoning_field"] = role_config.reasoning_field
            if role_config.reasoning_values:
                role_data["reasoning_values"] = dict(role_config.reasoning_values)
            if role_config.allow_insecure_http:
                role_data["allow_insecure_http"] = True
            if not role_data:
                continue
            if role_config.provider != "openai":
                role_data["provider"] = role_config.provider
            data["roles"][role_name] = role_data

    config_path.parent.mkdir(parents=True, exist_ok=True)
    content = yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False)
    tmp_path = config_path.parent / f".{config_path.name.lstrip('.')}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        _apply_private_file_permissions(tmp_path)
        os.replace(tmp_path, config_path)
        _apply_private_file_permissions(config_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def create_sample_config() -> None:
    """若配置文件不存在，则在 ~/.hydra-code 创建中文示例配置。"""
    config_path = get_config_path()
    if config_path.exists():
        return

    sample_config = """# Hydra Code 配置文件
# 路径：~/.hydra-code。此文件不存放明文 API 密钥，仅允许 api_key_ref 引用：
# - 本机加密存储：在交互模式运行 /key set <模型名>（Windows DPAPI 加密）或使用 hydra web 工作台配置；
# - CI / 容器环境：使用 env:<环境变量名> 引用。
# 说明：provider 仅用于协议适配，目前支持 openai / openai-compatible / deepseek / azure；
# 其他兼容 OpenAI 协议的服务商统一填 provider: "openai" 并配置对应的 base_url。

# 默认启动模式：
# - single_model_mode: false 时支持 auto / leader / parallel
# - single_model_mode: true 时使用 default_work_mode 指定的单模型角色（fast / pro / sonnet / opus）
single_model_mode: false
default_work_mode: auto

max_tokens: 4096
temperature: 0.0
auto_approve: false
# auto_compact: true   # 达到上下文窗口预算 80% 时自动压缩历史对话
# verify_after_edit: true # 修改源码文件后未运行验证命令时自动提醒一次
# request_timeout: 120 # 全局默认请求超时（秒），可在模型或角色上覆盖
# max_turns: 0         # 0 表示交互模式不设轮数硬上限（依赖环路检测）；非交互模式默认 50 轮
# default_reasoning_effort: high # 全局默认思考强度（default/off/low/medium/high/xhigh/max 或自定义值）

# 角色映射：按“轻量经济 → 旗舰统筹”四级梯队引用下方 models 中的模型名，也支持内联完整参数。
roles:
  fast: "deepseek-chat"
  pro: "qwen-plus"
  sonnet: "deepseek-chat"
  opus: "glm-4"

# 可复用的模型库定义
models:
  deepseek-chat:
    provider: "deepseek"
    api_key_ref: "env:DEEPSEEK_API_KEY"
    base_url: "https://api.deepseek.com/v1"
    model_name: "deepseek-chat"
    description: "DeepSeek 官方 OpenAI 兼容接口"
    max_tokens: 4096
    # context_window: 128000  # 可选：显式指定上下文窗口 Token 数
    # request_timeout: 120    # 可选：覆盖全局请求超时（秒）
    # allow_insecure_http: false # 默认仅允许 HTTPS 与本机回环 HTTP；连接内网 HTTP 时才设为 true
    # reasoning_preset: "auto" # 可选：auto / reasoning_effort / enable_thinking / thinking_budget / thinking_object / none / custom
    # reasoning_effort: "high" # 可选：该模型默认思考强度
    # reasoning_field: "extra_body" # 可选：自定义字段路径（支持点号嵌套或 extra_body 对象合并）
    # reasoning_values:        # 可选：各档位与自定义强度映射值
    #   low: { enable_thinking: true, thinking_budget: 2048 }
    #   deep: { enable_thinking: true, thinking_budget: 24576 }
    # 可选：每百万 Token 单价（配置后 /stats 与 --output-format json 会核算估算费用）
    # input_price_per_1m: 0.27
    # output_price_per_1m: 1.10
    # cached_price_per_1m: 0.07
    # currency: "USD"

  qwen-plus:
    provider: "openai"
    api_key_ref: "env:DASHSCOPE_API_KEY"
    base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model_name: "qwen-plus"
    description: "通义千问 OpenAI 兼容接口"
    max_tokens: 4096

  glm-4:
    provider: "openai"
    api_key_ref: "env:ZHIPU_API_KEY"
    base_url: "https://open.bigmodel.cn/api/paas/v4"
    model_name: "glm-4-plus"
    description: "智谱 GLM OpenAI 兼容接口"
    max_tokens: 4096

  azure-openai:
    provider: "azure"
    api_key_ref: "env:AZURE_OPENAI_API_KEY"
    base_url: "https://your-resource.openai.azure.com"
    model_name: "your-deployment-name"
    api_version: "2024-05-01-preview"
    description: "Azure OpenAI 部署示例"
    max_tokens: 4096
"""

    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        f.write(sample_config)
    _apply_private_file_permissions(config_path)
