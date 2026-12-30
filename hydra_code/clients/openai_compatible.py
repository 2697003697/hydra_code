"""
OpenAI兼容API客户端。
支持StepFun、Qwen、DeepSeek、GLM等OpenAI兼容API。
"""

import asyncio
import json
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Optional

import httpx
import openai
from openai import AsyncOpenAI, AsyncAzureOpenAI

from .base import BaseClient, Message, Role, TokenUsage, ToolCall, ToolDefinition
from ..credentials import mask_secret
from ..reasoning import (
    ReasoningProfile,
    get_reasoning_effort_override,
    normalize_reasoning_effort,
    resolve_reasoning_injection,
)
from ..security import validate_provider_base_url
from ..ui import emit_runtime_log


DEFAULT_AZURE_API_VERSION = "2024-05-01-preview"


@dataclass
class _StreamCall:
    order: int
    index: Optional[int] = None
    id: str = ""
    name: str = ""
    arguments: str = ""

    def sort_key(self) -> tuple[int, int]:
        return (self.index if self.index is not None else self.order, self.order)


class OpenAICompatibleClient(BaseClient):
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model_name: str,
        enable_reasoning: bool = True,
        provider: str = "openai",
        request_timeout: Optional[float] = None,
        api_version: Optional[str] = None,
        *,
        reasoning_profile: Optional[ReasoningProfile] = None,
        reasoning_effort: Optional[str] = None,
        reasoning_fallback_effort: Optional[str] = "high",
        allow_insecure_http: bool = False,
    ):
        self._api_key = api_key or ""
        self.base_url = validate_provider_base_url(
            base_url, allow_insecure_http=bool(allow_insecure_http)
        )
        self.allow_insecure_http = bool(allow_insecure_http)
        self.model_name = model_name
        self.enable_reasoning = enable_reasoning
        self.provider = provider.lower()
        self.api_version = (api_version or "").strip() or DEFAULT_AZURE_API_VERSION
        self.reasoning_profile = reasoning_profile or ReasoningProfile()
        self.reasoning_effort = normalize_reasoning_effort(reasoning_effort)
        self.reasoning_fallback_effort = normalize_reasoning_effort(reasoning_fallback_effort)
        self._supports_stream_options: bool = True
        self._supports_enable_thinking: bool = True
        self._reasoning_disabled: bool = False
        self._downgraded_high_efforts: set[str] = set()
        self._supports_temperature: bool = True
        timeout_val = float(request_timeout) if request_timeout and request_timeout > 0 else 120.0
        self.request_timeout = timeout_val
        self.retry_delays: tuple[float, ...] = (1.0, 2.0, 4.0)
        self.retry_jitter: float = 0.25
        self.max_retry_elapsed: float = 30.0
        self._http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_val, connect=min(30.0, timeout_val))
        )
        
        if self.provider == "azure":
            self._client = AsyncAzureOpenAI(
                api_key=api_key,
                azure_endpoint=self.base_url,
                api_version=self.api_version,
                http_client=self._http_client,
                max_retries=0,
            )
        else:
            self._client = AsyncOpenAI(
                api_key=api_key,
                base_url=self.base_url,
                http_client=self._http_client,
                max_retries=0,
            )

    async def aclose(self) -> None:
        """安全关闭 SDK 客户端与底层 HTTP 连接池，避免连接泄漏。"""
        try:
            close_fn = getattr(self._client, "close", None)
            if callable(close_fn):
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
        except Exception:
            pass
        try:
            if not self._http_client.is_closed:
                await self._http_client.aclose()
        except Exception:
            pass

    def set_reasoning_effort(self, effort: Optional[str]) -> None:
        """原地更新客户端默认思考强度并清除历史降级状态，无需重建 HTTP 连接池。"""
        self.reasoning_effort = normalize_reasoning_effort(effort)
        self._reasoning_disabled = False
        self._supports_enable_thinking = True
        self._downgraded_high_efforts.clear()

    def _strip_reasoning_kwargs(self, kwargs: dict[str, Any], meta: dict[str, Any]) -> None:
        for key in meta.get("top_keys") or ():
            kwargs.pop(key, None)
        extra_keys = meta.get("extra_keys") or ()
        if extra_keys and isinstance(kwargs.get("extra_body"), dict):
            extra = dict(kwargs["extra_body"])
            for key in extra_keys:
                extra.pop(key, None)
            if extra:
                kwargs["extra_body"] = extra
            else:
                kwargs.pop("extra_body", None)

    def _apply_reasoning_params(
        self,
        kwargs: dict[str, Any],
        *,
        effort_override: Optional[str] = None,
    ) -> dict[str, Any]:
        """按模型思考配置与当前覆盖强度为请求注入参数，并返回降级跟踪元数据。"""
        if not self._supports_temperature:
            kwargs.pop("temperature", None)
        empty_meta: dict[str, Any] = {
            "effective_preset": "",
            "effective_effort": None,
            "field": "",
            "top_keys": [],
            "extra_keys": [],
            "from_override": False,
        }
        if not self.enable_reasoning or self._reasoning_disabled:
            return empty_meta

        ctx_override = get_reasoning_effort_override()
        from_override = effort_override is not None or ctx_override is not None
        chosen = effort_override if effort_override is not None else ctx_override
        if chosen is None:
            chosen = self.reasoning_effort
        fallback = None if from_override else self.reasoning_fallback_effort

        norm_chosen = normalize_reasoning_effort(chosen)
        if norm_chosen and norm_chosen.lower() in self._downgraded_high_efforts:
            chosen = "high"

        top_level, extra_body, meta = resolve_reasoning_injection(
            self.reasoning_profile,
            chosen,
            provider=self.provider,
            base_url=self.base_url,
            model_name=self.model_name,
            fallback_effort=fallback,
        )
        eff = meta.get("effective_effort")
        if eff and str(eff).lower() in self._downgraded_high_efforts:
            top_level, extra_body, meta = resolve_reasoning_injection(
                self.reasoning_profile,
                "high",
                provider=self.provider,
                base_url=self.base_url,
                model_name=self.model_name,
                fallback_effort=None,
            )
        if not self._supports_enable_thinking and "enable_thinking" in extra_body:
            return empty_meta

        meta["from_override"] = from_override
        merged_extra = dict(extra_body) if extra_body else {}
        applied_top: list[str] = []
        for k, v in top_level.items():
            if k == "reasoning_effort":
                kwargs[k] = v
                applied_top.append(k)
            else:
                merged_extra[k] = v
        applied_extra: list[str] = []
        if merged_extra:
            existing_extra = kwargs.get("extra_body")
            merged = dict(existing_extra) if isinstance(existing_extra, dict) else {}
            for k, v in merged_extra.items():
                merged[k] = v
                applied_extra.append(k)
            kwargs["extra_body"] = merged
        meta["top_keys"] = applied_top
        meta["extra_keys"] = applied_extra
        return meta

    def _convert_messages(self, messages: list[Message]) -> list[dict[str, Any]]:
        result = []
        for msg in messages:
            if msg.role == Role.TOOL:
                result.append({
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id or "",
                    "content": msg.content or "",
                })
            else:
                result.append(msg.to_dict())
        return result

    def _convert_tools(self, tools: Optional[list[ToolDefinition]]) -> Optional[list[dict[str, Any]]]:
        if not tools:
            return None
        return [tool.to_dict() for tool in tools]

    @staticmethod
    def _unique_call_id(raw_id: Any, idx: int, seen: set[str]) -> str:
        """生成单次助手响应内非空且唯一的工具调用 ID。"""
        cleaned = str(raw_id).strip() if raw_id is not None else ""
        base = cleaned or f"call_{idx}"
        call_id = base
        suffix = idx
        while call_id in seen:
            call_id = f"{base}_{suffix}"
            suffix += 1
        seen.add(call_id)
        return call_id

    def _parse_tool_calls(self, tool_calls_data: list[Any]) -> list[ToolCall]:
        result = []
        seen_ids: set[str] = set()
        for idx, tc in enumerate(tool_calls_data):
            args, parse_error = self._parse_arguments(tc.function.arguments)
            result.append(ToolCall(
                id=self._unique_call_id(tc.id, idx, seen_ids),
                name=tc.function.name,
                arguments=args,
                parse_error=parse_error,
            ))
        return result

    @staticmethod
    def _parse_arguments(raw: Any) -> tuple[dict[str, Any], Optional[str]]:
        """解析工具参数 JSON；返回 (参数字典, 错误说明)，非法参数绝不执行。"""
        if isinstance(raw, dict):
            return raw, None
        text = raw or ""
        if not isinstance(text, str):
            text = str(text)
        if not text.strip():
            return {}, None
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, dict):
            return {}, (
                f"工具参数不是合法 JSON 对象（已接收 {len(text)} 字符，"
                "可能因 max_tokens 不足被截断）"
            )
        return parsed, None

    @staticmethod
    def _extract_usage(raw_usage: Any) -> Optional[TokenUsage]:
        if raw_usage is None:
            return None
        prompt_tokens = int(getattr(raw_usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(raw_usage, "completion_tokens", 0) or 0)
        cached_tokens = 0
        details = getattr(raw_usage, "prompt_tokens_details", None)
        if details is not None:
            cached_tokens = int(getattr(details, "cached_tokens", 0) or 0)
        if not cached_tokens:
            cached_tokens = int(getattr(raw_usage, "prompt_cache_hit_tokens", 0) or 0)
        if prompt_tokens == 0 and completion_tokens == 0 and cached_tokens == 0:
            return None
        return TokenUsage(
            prompt_tokens=max(0, prompt_tokens),
            completion_tokens=max(0, completion_tokens),
            cached_tokens=max(0, cached_tokens),
            estimated=False,
        )

    @staticmethod
    def _estimate_usage(
        messages: list[Message],
        content: Optional[str],
        reasoning_content: Optional[str],
        tool_calls: list[ToolCall],
    ) -> TokenUsage:
        from ..memory import count_tokens

        prompt_parts: list[str] = []
        for msg in messages:
            if msg.content:
                prompt_parts.append(msg.content)
            for tc in msg.tool_calls or []:
                prompt_parts.append(tc.name)
                try:
                    prompt_parts.append(json.dumps(tc.arguments, ensure_ascii=False))
                except (TypeError, ValueError):
                    pass
        completion_parts: list[str] = []
        if content:
            completion_parts.append(content)
        if reasoning_content:
            completion_parts.append(reasoning_content)
        for tc in tool_calls:
            completion_parts.append(tc.name)
            try:
                completion_parts.append(json.dumps(tc.arguments, ensure_ascii=False))
            except (TypeError, ValueError):
                pass
        return TokenUsage(
            prompt_tokens=count_tokens("\n".join(prompt_parts)),
            completion_tokens=count_tokens("\n".join(completion_parts)),
            cached_tokens=0,
            estimated=True,
        )

    def _redact_text(self, text: str) -> str:
        raw = str(text or "")
        secret = (self._api_key or "").strip()
        if len(secret) >= 4 and secret in raw:
            return raw.replace(secret, mask_secret(secret))
        return raw

    @staticmethod
    def _extract_reasoning_text(obj: Any) -> Optional[str]:
        if obj is None:
            return None
        val = getattr(obj, "reasoning_content", None)
        if val:
            return str(val)
        alt = getattr(obj, "reasoning", None)
        if alt:
            return str(alt)
        return None

    @staticmethod
    def _is_retryable_error(exc: Exception) -> bool:
        if isinstance(exc, (
            openai.RateLimitError,
            openai.APITimeoutError,
            openai.APIConnectionError,
            openai.InternalServerError,
        )):
            return True
        if isinstance(exc, openai.APIStatusError):
            return getattr(exc, "status_code", None) in (408, 429, 500, 502, 503, 504)
        return isinstance(exc, (
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.PoolTimeout,
            httpx.ProtocolError,
            httpx.RemoteProtocolError,
            ConnectionError,
        ))

    @staticmethod
    def _parse_retry_after(exc: Exception) -> Optional[float]:
        """从响应头提取 Retry-After（支持秒数与 HTTP-date）。"""
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
        if not headers:
            return None
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw is None:
            return None
        text = str(raw).strip()
        if not text:
            return None
        try:
            seconds = float(text)
            return max(0.0, seconds) if seconds >= 0 else None
        except ValueError:
            pass
        try:
            target = parsedate_to_datetime(text)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _is_param_rejection_error(err: Exception, lower_err: str) -> bool:
        status = getattr(err, "status_code", None)
        if status in (400, 422):
            return True
        return any(
            token in lower_err
            for token in (
                "400",
                "422",
                "invalid",
                "unknown",
                "unsupported",
                "unrecognized",
                "extra_forbidden",
                "not allowed",
                "not supported",
                "bad request",
                "must be",
                "参数错误",
                "不支持",
            )
        )

    @staticmethod
    def _should_downgrade_high_effort(err_text: str, eff: str, injected_keys: list[str]) -> bool:
        if eff not in ("xhigh", "max"):
            return False
        if eff == "xhigh" and "xhigh" in err_text:
            return True
        return any(tok in err_text for tok in (*injected_keys, "reasoning", "effort", "thinking") if tok)

    @staticmethod
    def _patch_messages_for_error(kwargs: dict[str, Any], lower_err: str) -> Optional[str]:
        msgs = kwargs.get("messages")
        if not isinstance(msgs, list) or not msgs:
            return None
        if "reasoning_content" in lower_err:
            if any(k in lower_err for k in ("missing", "required", "empty")):
                last_user_idx = max(
                    (i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "user"),
                    default=-1,
                )
                changed = False
                patched = []
                for i, m in enumerate(msgs):
                    if (
                        isinstance(m, dict)
                        and i > last_user_idx
                        and m.get("role") == "assistant"
                        and m.get("tool_calls")
                        and "reasoning_content" not in m
                    ):
                        patched.append({**m, "reasoning_content": ""})
                        changed = True
                    else:
                        patched.append(m)
                if changed:
                    kwargs["messages"] = patched
                    return "补齐当前轮缺失的 reasoning_content"
                return None
            changed = False
            patched = []
            for m in msgs:
                if isinstance(m, dict) and "reasoning_content" in m:
                    copy_msg = dict(m)
                    copy_msg.pop("reasoning_content", None)
                    patched.append(copy_msg)
                    changed = True
                else:
                    patched.append(m)
            if changed:
                kwargs["messages"] = patched
                return "剥离历史消息中的 reasoning_content"
            return None
        if "content" in lower_err:
            changed = False
            patched = []
            for m in msgs:
                if (
                    isinstance(m, dict)
                    and m.get("role") == "assistant"
                    and m.get("tool_calls")
                    and "content" not in m
                ):
                    patched.append({**m, "content": ""})
                    changed = True
                else:
                    patched.append(m)
            if changed:
                kwargs["messages"] = patched
                return "补齐 assistant tool_calls 缺失的 content 字段"
        return None

    async def _create_with_retry(
        self,
        kwargs: dict[str, Any],
        *,
        reasoning_meta: Optional[dict[str, Any]] = None,
    ) -> Any:
        attempt = 0
        slept_total = 0.0
        meta = dict(reasoning_meta) if reasoning_meta else None
        downgraded_this_call = False
        patched_msg_reasons: set[str] = set()
        while True:
            try:
                return await self._client.chat.completions.create(**kwargs)
            except Exception as e:
                error_msg = self._redact_text(str(e))
                lower_err = error_msg.lower()
                is_param_err = self._is_param_rejection_error(e, lower_err)
                if "stream_options" in kwargs and "stream_options" in lower_err:
                    self._supports_stream_options = False
                    kwargs.pop("stream_options", None)
                    emit_runtime_log(
                        f"上游不支持 stream_options，已自动剥离重试（{self.model_name}）",
                        level="warn",
                        category="llm",
                        detail=error_msg,
                    )
                    continue
                if (
                    is_param_err
                    and "temperature" in kwargs
                    and "temperature" in lower_err
                    and any(
                        tok in lower_err
                        for tok in (
                            "unsupported", "not support", "only", "invalid",
                            "reasoning", "thinking", "does not support",
                            "must be", "参数", "不支持",
                        )
                    )
                ):
                    self._supports_temperature = False
                    kwargs.pop("temperature", None)
                    emit_runtime_log(
                        f"上游拒绝 temperature 参数，已自动剥离重试（{self.model_name}）",
                        level="warn",
                        category="llm",
                        detail=error_msg,
                    )
                    continue
                if meta and (meta.get("top_keys") or meta.get("extra_keys")) and is_param_err:
                    eff = str(meta.get("effective_effort") or "").lower()
                    injected_keys = [
                        str(k).lower()
                        for k in (*(meta.get("top_keys") or ()), *(meta.get("extra_keys") or ()))
                    ]
                    field_tail = str(meta.get("field") or "").split(".")[-1].lower()
                    if (
                        not downgraded_this_call
                        and self._should_downgrade_high_effort(lower_err, eff, injected_keys)
                    ):
                        downgraded_this_call = True
                        self._strip_reasoning_kwargs(kwargs, meta)
                        self._downgraded_high_efforts.add(eff)
                        meta = self._apply_reasoning_params(kwargs, effort_override="high")
                        emit_runtime_log(
                            f"思考强度 {eff} 被拒绝，降级为 high 重试（{self.model_name}）",
                            level="warn",
                            category="llm",
                            detail=error_msg,
                        )
                        continue
                    match_tokens = set(injected_keys) | {
                        "enable_thinking",
                        "reasoning_effort",
                        "thinking_budget",
                        "budget_tokens",
                        "budget",
                        "thinking",
                        "reasoning",
                        "effort",
                        "extra_body",
                        "extra inputs",
                        "参数错误",
                        "不支持思考",
                        "思考",
                    }
                    if field_tail:
                        match_tokens.add(field_tail)
                    if any(tok in lower_err for tok in match_tokens if tok):
                        self._strip_reasoning_kwargs(kwargs, meta)
                        # off 档位或临时覆盖（路由/压缩）被拒时只剥离当次参数，不污染后续常规请求
                        if eff != "off" and not meta.get("from_override"):
                            if "enable_thinking" in injected_keys:
                                self._supports_enable_thinking = False
                            self._reasoning_disabled = True
                        emit_runtime_log(
                            f"思考参数被拒绝，已剥离并重试（{self.model_name}）",
                            level="warn",
                            category="llm",
                            detail=error_msg,
                        )
                        meta = None
                        continue
                if is_param_err:
                    patch_reason = self._patch_messages_for_error(kwargs, lower_err)
                    if patch_reason and patch_reason not in patched_msg_reasons:
                        patched_msg_reasons.add(patch_reason)
                        emit_runtime_log(
                            f"触发消息体 400 自愈：{patch_reason}（{self.model_name}）",
                            level="warn",
                            category="llm",
                            detail=error_msg,
                        )
                        continue
                if self._is_retryable_error(e) and attempt < len(self.retry_delays):
                    base_delay = self.retry_delays[attempt]
                    retry_after = self._parse_retry_after(e)
                    if retry_after is not None:
                        delay = retry_after
                    elif base_delay > 0:
                        jitter = max(0.0, float(self.retry_jitter))
                        delay = base_delay * random.uniform(max(0.0, 1.0 - jitter), 1.0 + jitter)
                    else:
                        delay = 0.0
                    # 按累计退避等待时长核算预算，避免单次慢请求耗时直接耗尽重试机会
                    if self.max_retry_elapsed > 0:
                        remaining = self.max_retry_elapsed - slept_total
                        if remaining <= 0 or (retry_after is not None and retry_after > remaining):
                            raise Exception(error_msg) from None
                        if delay > remaining:
                            delay = remaining
                    attempt += 1
                    emit_runtime_log(
                        f"请求异常，准备第 {attempt} 次重试（等待 {delay:.1f}s，{self.model_name}）",
                        level="warn",
                        category="llm",
                        detail=error_msg,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                        slept_total += delay
                    continue
                raise Exception(error_msg) from None

    async def chat(
        self,
        messages: list[Message],
        tools: Optional[list[ToolDefinition]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
        *,
        reasoning_effort: Optional[str] = None,
    ) -> Message:
        converted_messages = self._convert_messages(messages)
        converted_tools = self._convert_tools(tools)

        kwargs: dict[str, Any] = {
            "model": self.model_name,
            "messages": converted_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }

        if converted_tools:
            kwargs["tools"] = converted_tools
        
        reasoning_meta = self._apply_reasoning_params(kwargs, effort_override=reasoning_effort)

        response = await self._create_with_retry(kwargs, reasoning_meta=reasoning_meta)

        if not response.choices:
            return Message(role=Role.ASSISTANT, content=None)

        choice = response.choices[0]
        content = choice.message.content
        tool_calls = None

        if choice.message.tool_calls:
            tool_calls = self._parse_tool_calls(choice.message.tool_calls)
        
        reasoning_content = self._extract_reasoning_text(choice.message)

        usage = self._extract_usage(getattr(response, "usage", None))
        if usage is None:
            usage = self._estimate_usage(messages, content, reasoning_content, tool_calls or [])

        return Message(
            role=Role.ASSISTANT,
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls or [],
            usage=usage,
        )

    async def chat_stream(
        self,
        messages: list[Message],
        tools: Optional[list[ToolDefinition]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
        on_content: Optional[Callable[[str], None]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
        on_tool_update: Optional[Callable[[str, str], None]] = None,
        *,
        reasoning_effort: Optional[str] = None,
    ) -> Message:
        converted_messages = self._convert_messages(messages)
        converted_tools = self._convert_tools(tools)

        kwargs: dict[str, Any] = {
            "model": self.model_name,
            "messages": converted_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
        }

        if converted_tools:
            kwargs["tools"] = converted_tools
        if self._supports_stream_options:
            kwargs["stream_options"] = {"include_usage": True}
        
        reasoning_meta = self._apply_reasoning_params(kwargs, effort_override=reasoning_effort)
        call_started = time.monotonic()
        effort_label = str(reasoning_meta.get("effective_effort") or "default")
        emit_runtime_log(
            f"发起流式请求 model={self.model_name} msgs={len(converted_messages)} "
            f"tools={len(converted_tools or ())} max_tokens={max_tokens} effort={effort_label}",
            level="debug",
            category="llm",
        )

        retry_safe_content = on_content is None or bool(getattr(on_content, "_retry_safe", False))
        stream_attempt = 0
        stream_slept = 0.0

        while True:
            try:
                stream = await self._create_with_retry(kwargs, reasoning_meta=reasoning_meta)
            except Exception as e:
                err_msg = self._redact_text(str(e))
                emit_runtime_log(
                    f"模型请求失败（{self.model_name}）",
                    level="error",
                    category="llm",
                    detail=err_msg,
                )
                raise

            content_parts: list[str] = []
            thinking_parts: list[str] = []
            slots: list[_StreamCall] = []
            by_index: dict[int, _StreamCall] = {}
            by_id: dict[str, _StreamCall] = {}
            by_pair: dict[tuple[int, str], _StreamCall] = {}
            last_call: Optional[_StreamCall] = None
            stream_usage: Optional[TokenUsage] = None
            emitted_content = False
            last_yield = time.monotonic()

            def _incomplete(call: _StreamCall) -> bool:
                return not call.arguments.strip() or self._parse_arguments(call.arguments)[1] is not None

            def _resolve_call(index: Optional[int], call_id: str) -> _StreamCall:
                nonlocal last_call
                if index is None:
                    call = by_id.get(call_id) if call_id else last_call
                elif not call_id:
                    call = by_index.get(index)
                    # 有些服务仅在首片给 ID，后续才开始按序发送 index。
                    if call is None and 0 <= index < len(slots):
                        pending = slots[index]
                        if pending.index is None and _incomplete(pending):
                            call = pending
                else:
                    # 某些服务复用 index 或 ID，交错的分片必须优先按二者的组合续传。
                    call = by_pair.get((index, call_id))
                    if call is None:
                        pending = by_id.get(call_id)
                        if pending is not None and pending.index is None:
                            # 首片可能缺少 index。已完整的调用不能和复用 ID 的新调用合并。
                            if _incomplete(pending):
                                call = pending
                        indexed = by_index.get(index)
                        if call is None and indexed is not None and not indexed.id:
                            call = indexed

                if call is None:
                    call = _StreamCall(order=len(slots))
                    slots.append(call)
                if index is not None:
                    call.index = index
                if call_id:
                    call.id = call_id
                if call.index is not None:
                    by_index[call.index] = call
                    if call.id:
                        by_pair[call.index, call.id] = call
                if call.id:
                    by_id[call.id] = call
                last_call = call
                return call

            stream_exc: Optional[Exception] = None
            try:
                async for chunk in stream:
                    now = time.monotonic()
                    # TCP 突发到达多个 SSE 分片时定期让出事件循环，避免饿死 WebSocket 发送协程
                    if now - last_yield >= 0.015:
                        await asyncio.sleep(0)
                        last_yield = time.monotonic()
                    chunk_usage = getattr(chunk, "usage", None)
                    if chunk_usage is not None:
                        parsed_usage = self._extract_usage(chunk_usage)
                        if parsed_usage is not None:
                            stream_usage = parsed_usage
                    if not chunk.choices:
                        continue

                    delta = chunk.choices[0].delta
                    if delta is None:
                        continue

                    reasoning_delta = self._extract_reasoning_text(delta)
                    if reasoning_delta:
                        if on_thinking:
                            on_thinking(reasoning_delta)
                        thinking_parts.append(reasoning_delta)

                    if delta.content:
                        emitted_content = True
                        if on_content:
                            on_content(delta.content)
                        content_parts.append(delta.content)

                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            tc_id = str(tc.id).strip() if getattr(tc, "id", None) is not None else ""
                            index = getattr(tc, "index", None)
                            current_tool = _resolve_call(int(index) if index is not None else None, tc_id)

                            if tc.function:
                                if tc.function.name:
                                    if not current_tool.name:
                                        current_tool.name = tc.function.name
                                        if on_tool_update and not tc.function.arguments:
                                            on_tool_update(current_tool.name, "")
                                    elif tc.function.name != current_tool.name:
                                        current_tool.name += tc.function.name

                                if tc.function.arguments:
                                    current_tool.arguments += tc.function.arguments
                                    if on_tool_update:
                                        on_tool_update(current_tool.name, tc.function.arguments)
            except Exception as e:
                stream_exc = e
            finally:
                close_fn = getattr(stream, "close", None) or getattr(stream, "aclose", None)
                if callable(close_fn):
                    try:
                        res = close_fn()
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception:
                        pass

            if stream_exc is None:
                break

            err_msg = self._redact_text(str(stream_exc))
            can_retry = (
                self._is_retryable_error(stream_exc)
                and stream_attempt < len(self.retry_delays)
                and (not emitted_content or retry_safe_content)
            )
            if can_retry:
                base_delay = self.retry_delays[stream_attempt]
                jitter = max(0.0, float(self.retry_jitter))
                delay = (
                    base_delay * random.uniform(max(0.0, 1.0 - jitter), 1.0 + jitter)
                    if base_delay > 0
                    else 0.0
                )
                if self.max_retry_elapsed > 0:
                    remaining = self.max_retry_elapsed - stream_slept
                    if remaining <= 0:
                        can_retry = False
                    elif delay > remaining:
                        delay = remaining
            if can_retry:
                stream_attempt += 1
                emit_runtime_log(
                    f"流式读取中断，准备第 {stream_attempt} 次重试（等待 {delay:.1f}s，{self.model_name}）",
                    level="warn",
                    category="llm",
                    detail=err_msg,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                    stream_slept += delay
                continue
            emit_runtime_log(
                f"流式调用失败（{self.model_name}）",
                level="error",
                category="llm",
                detail=err_msg,
            )
            raise Exception(err_msg) from None

        content = "".join(content_parts) or None
        reasoning_content = "".join(thinking_parts) or None
        tool_calls = []

        if slots:
            seen_ids: set[str] = set()
            for idx, tc_data in enumerate(sorted(slots, key=_StreamCall.sort_key)):
                args, parse_error = self._parse_arguments(tc_data.arguments)
                tool_calls.append(ToolCall(
                    id=self._unique_call_id(tc_data.id, idx, seen_ids),
                    name=tc_data.name,
                    arguments=args,
                    parse_error=parse_error,
                ))

        if stream_usage is None:
            stream_usage = self._estimate_usage(messages, content, reasoning_content, tool_calls)

        elapsed_ms = int((time.monotonic() - call_started) * 1000)
        tool_names = [tc.name for tc in tool_calls]
        parse_errors = [f"{tc.name}: {tc.parse_error}" for tc in tool_calls if tc.parse_error]
        emit_runtime_log(
            f"响应完成 model={self.model_name} {elapsed_ms}ms "
            f"tokens={stream_usage.prompt_tokens}/{stream_usage.completion_tokens}"
            + (f" tools={','.join(tool_names)}" if tool_names else ""),
            level="warn" if parse_errors else "info",
            category="llm",
            detail="; ".join(parse_errors) if parse_errors else "",
        )

        return Message(
            role=Role.ASSISTANT,
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
            usage=stream_usage,
        )

    def supports_tools(self) -> bool:
        return True


def create_client(
    api_key: str,
    base_url: str,
    model_name: str,
    enable_reasoning: bool = True,
    provider: str = "openai",
    request_timeout: Optional[float] = None,
    api_version: Optional[str] = None,
    *,
    reasoning_profile: Optional[ReasoningProfile] = None,
    reasoning_effort: Optional[str] = None,
    reasoning_fallback_effort: Optional[str] = "high",
    allow_insecure_http: bool = False,
) -> BaseClient:
    return OpenAICompatibleClient(
        api_key=api_key,
        base_url=base_url,
        model_name=model_name,
        enable_reasoning=enable_reasoning,
        provider=provider,
        request_timeout=request_timeout,
        api_version=api_version,
        reasoning_profile=reasoning_profile,
        reasoning_effort=reasoning_effort,
        reasoning_fallback_effort=reasoning_fallback_effort,
        allow_insecure_http=allow_insecure_http,
    )
