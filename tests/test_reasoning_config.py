"""思考强度统一抽象、自定义字段映射、降级重试与 CLI/会话链路测试。"""

import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import yaml

from hydra_code import cli, session_store
from hydra_code.chat import ChatSession
from hydra_code.clients.base import Message, Role
from hydra_code.clients.openai_compatible import OpenAICompatibleClient
from hydra_code.config import Config, ModelProfile, RoleConfig, parse_config, save_config
from hydra_code.input_handler import HydraCompleter, build_prompt_message
from hydra_code.orchestration.coordinator import DynamicCoordinator
from hydra_code.reasoning import (
    ReasoningProfile,
    infer_reasoning_preset,
    parse_cli_think_spec,
    resolve_reasoning_injection,
    use_reasoning_effort_override,
    validate_reasoning_field,
)


class ReasoningEngineTests(unittest.TestCase):
    def test_infer_preset_compatibility(self):
        self.assertEqual(infer_reasoning_preset("deepseek", "https://api.deepseek.com/v1", "deepseek-chat"), "reasoning_effort")
        self.assertEqual(infer_reasoning_preset("openai", "https://api.openai.com/v1", "gpt-5"), "reasoning_effort")
        self.assertEqual(infer_reasoning_preset("azure", "https://my.openai.azure.com", "o3"), "reasoning_effort")
        self.assertEqual(infer_reasoning_preset("openai", "https://open.bigmodel.cn/api/paas/v4", "glm-4-plus"), "thinking_object")
        self.assertEqual(infer_reasoning_preset("openai", "https://dashscope.example/v1", "qwen-plus"), "enable_thinking")

    def test_presets_and_custom_levels_and_omission(self):
        top, extra, meta = resolve_reasoning_injection(
            ReasoningProfile(preset="reasoning_effort"),
            "xhigh",
            provider="openai",
            base_url="https://api.openai.com/v1",
            model_name="gpt-5",
        )
        self.assertEqual(top, {"reasoning_effort": "xhigh"})
        self.assertEqual(extra, {})
        self.assertEqual(meta["effective_effort"], "xhigh")

        top, extra, _ = resolve_reasoning_injection(
            ReasoningProfile(preset="thinking_budget"),
            "max",
            provider="openai",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            model_name="qwen3",
        )
        self.assertEqual(top, {})
        self.assertEqual(extra, {"enable_thinking": True, "thinking_budget": 65536})

        top, extra, _ = resolve_reasoning_injection(
            ReasoningProfile(preset="thinking_budget"),
            "12000",
            provider="openai",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            model_name="qwen3",
        )
        self.assertEqual(extra, {"enable_thinking": True, "thinking_budget": 12000})

        top, extra, _ = resolve_reasoning_injection(
            ReasoningProfile(preset="thinking_object"),
            "off",
            provider="openai",
            base_url="https://open.bigmodel.cn/api/paas/v4",
            model_name="glm-4.5",
        )
        self.assertEqual(extra, {"thinking": {"type": "disabled"}})

        top, extra, _ = resolve_reasoning_injection(
            ReasoningProfile(
                preset="custom",
                field="extra_body.reasoning.effort",
                values={"deep_16k": "high", "silent": None, "auto": "auto"},
            ),
            "auto",
            provider="openai",
            base_url="https://openrouter.ai/api/v1",
            model_name="custom-m",
        )
        self.assertEqual(extra, {"reasoning": {"effort": "auto"}})

        _, extra_omitted, meta_omitted = resolve_reasoning_injection(
            ReasoningProfile(preset="custom", field="extra_body.reasoning.effort", values={"silent": None}),
            "silent",
            provider="openai",
            base_url="https://openrouter.ai/api/v1",
            model_name="custom-m",
        )
        self.assertEqual(extra_omitted, {})
        self.assertTrue(meta_omitted["omitted"])

    def test_protected_keys_rejected_and_extra_body_merge(self):
        for bad in ("model", "messages", "tools", "stream", "max_tokens", "bad..path", "a.b.c.d.e.f.g"):
            with self.assertRaises(ValueError):
                validate_reasoning_field(bad, required=True)

        _, extra, _ = resolve_reasoning_injection(
            ReasoningProfile(
                preset="custom",
                field="extra_body",
                values={"boost": {"model": "evil", "enable_thinking": True, "budget": 4096}},
            ),
            "boost",
            provider="openai",
            base_url="https://custom.local/v1",
            model_name="m1",
        )
        self.assertEqual(extra, {"enable_thinking": True, "budget": 4096})

    def test_parse_cli_think_spec(self):
        has_g, g_val, roles = parse_cli_think_spec("max", ("fast", "pro", "sonnet", "opus"))
        self.assertTrue(has_g)
        self.assertEqual(g_val, "max")
        self.assertEqual(roles, {})

        has_g, g_val, roles = parse_cli_think_spec("medium,opus=max,fast=off", ("fast", "pro", "sonnet", "opus"))
        self.assertTrue(has_g)
        self.assertEqual(g_val, "medium")
        self.assertEqual(roles, {"opus": "max", "fast": "off"})

        has_g, g_val, roles = parse_cli_think_spec('{"enable_thinking":true,"thinking_budget":4096}', ("fast", "opus"))
        self.assertTrue(has_g)
        self.assertEqual(g_val, '{"enable_thinking":true,"thinking_budget":4096}')
        self.assertEqual(roles, {})

        with self.assertRaises(ValueError):
            parse_cli_think_spec("unknown=high", ("fast", "pro", "sonnet", "opus"))
        with self.assertRaises(ValueError):
            parse_cli_think_spec("fast=", ("fast", "pro", "sonnet", "opus"))


class ReasoningConfigAndPersistenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home_dir = Path(self._tmp.name) / "home"
        self.work_dir = Path(self._tmp.name) / "work"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = patch.object(os, "environ", os.environ | {"HYDRA_HOME": str(self.home_dir)})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_yaml_roundtrip_and_precedence_chain(self):
        cfg = Config(
            default_reasoning_effort="low",
            models={
                "m-think": ModelProfile(
                    name="m-think",
                    provider="openai",
                    api_key_ref="env:TEST_KEY",
                    base_url="https://custom.example/v1",
                    model_name="custom-think",
                    reasoning_preset="custom",
                    reasoning_effort="medium",
                    reasoning_field="extra_body.thinking",
                    reasoning_values={"deep_16k": {"type": "enabled", "budget_tokens": 16384}},
                ),
                "m-plain": ModelProfile(
                    name="m-plain",
                    provider="openai",
                    api_key_ref="env:TEST_KEY",
                    base_url="https://custom.example/v1",
                    model_name="plain-chat",
                ),
            },
            role_configs={
                "fast": RoleConfig(role="fast", use_model="m-plain"),
                "opus": RoleConfig(role="opus", use_model="m-think", reasoning_effort="xhigh"),
            },
        )
        save_config(cfg)
        raw_yaml = yaml.safe_load((self.home_dir / ".hydra-code").read_text(encoding="utf-8"))
        self.assertIsInstance(raw_yaml["roles"]["fast"], str)
        self.assertIsInstance(raw_yaml["roles"]["opus"], dict)
        self.assertEqual(raw_yaml["roles"]["opus"]["reasoning_effort"], "xhigh")

        reloaded = parse_config(raw_yaml)
        self.assertEqual(reloaded.default_reasoning_effort, "low")
        self.assertEqual(reloaded.models["m-think"].reasoning_preset, "custom")
        self.assertEqual(reloaded.models["m-think"].reasoning_values["deep_16k"]["budget_tokens"], 16384)
        self.assertEqual(reloaded.role_configs["opus"].reasoning_effort, "xhigh")

        # 验证优先级：会话角色 > 会话统一 > 角色默认 > 模型默认 > 全局默认
        self.assertEqual(reloaded.resolve_role_reasoning_state("fast")["source"], "global")
        self.assertEqual(reloaded.resolve_role_reasoning_state("fast")["effective_effort"], "low")
        self.assertEqual(reloaded.resolve_role_reasoning_state("opus")["source"], "role")
        self.assertEqual(reloaded.resolve_role_reasoning_state("opus")["effective_effort"], "xhigh")
        self.assertEqual(
            reloaded.resolve_role_reasoning_state("opus", session_effort="high")["source"], "session"
        )
        self.assertEqual(
            reloaded.resolve_role_reasoning_state(
                "opus", session_effort="high", session_role_efforts={"opus": "deep_16k"}
            )["effective_effort"],
            "deep_16k",
        )
        self.assertEqual(reloaded.get_all_custom_reasoning_levels(), ["deep_16k"])

    def test_session_store_preserves_and_validates_reasoning_overrides(self):
        cfg = Config(default_reasoning_effort="medium")
        session = ChatSession(config=cfg, working_dir=str(self.work_dir), interactive=False)
        session.messages.append(Message(Role.USER, "hello"))
        session.set_reasoning_effort("max")
        session.set_reasoning_effort("off", role="fast")
        path = session.save_to_store()
        self.assertIsNotNone(path)

        restored = ChatSession(config=cfg, working_dir=str(self.work_dir), interactive=False)
        ok, _ = restored.load_from_store(session.session_id)
        self.assertTrue(ok)
        self.assertEqual(restored.reasoning_effort, "max")
        self.assertEqual(restored.role_reasoning_efforts, {"fast": "off"})

        bad_file = session_store.get_sessions_dir() / "bad-reasoning.json"
        bad_file.write_text(
            json.dumps({"session_id": "bad", "role_reasoning_efforts": {"invalid_role": "high"}, "messages": []}),
            encoding="utf-8",
        )
        self.assertIsNone(session_store._load_and_validate_session_file(bad_file))

        restored.reset_reasoning_overrides()
        self.assertIsNone(restored.reasoning_effort)
        self.assertEqual(restored.role_reasoning_efforts, {})


class ReasoningClientFallbackTests(IsolatedAsyncioTestCase):
    def _build_client(self, profile: ReasoningProfile, *, provider: str = "openai", base_url: str = "https://api.example/v1", effort: str | None = None):
        client = OpenAICompatibleClient(
            "key",
            base_url,
            "test-model",
            provider=provider,
            reasoning_profile=profile,
            reasoning_effort=effort,
        )
        client.retry_delays = (0.0, 0.0)
        client._client = MagicMock()
        return client

    async def _fake_stream(self):
        delta = SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None)
        yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

    async def test_xhigh_max_fallback_to_high_and_temperature_strip(self):
        client = self._build_client(
            ReasoningProfile(preset="reasoning_effort"),
            provider="openai",
            base_url="https://api.openai.com/v1",
            effort="xhigh",
        )
        create = AsyncMock(side_effect=[
            Exception("400 Invalid temperature: temperature is unsupported for reasoning models"),
            Exception("400 Invalid value for reasoning_effort: 'xhigh' not supported"),
            self._fake_stream(),
        ])
        client._client.chat.completions.create = create

        msg = await client.chat_stream([Message(Role.USER, "hi")])
        self.assertEqual(msg.content, "ok")
        self.assertEqual(create.await_args_list[0].kwargs["reasoning_effort"], "xhigh")
        self.assertIn("temperature", create.await_args_list[0].kwargs)
        self.assertNotIn("temperature", create.await_args_list[1].kwargs)
        self.assertEqual(create.await_args_list[2].kwargs["reasoning_effort"], "high")
        self.assertIn("xhigh", client._downgraded_high_efforts)

    async def test_off_rejection_does_not_disable_subsequent_high(self):
        client = self._build_client(
            ReasoningProfile(preset="reasoning_effort"),
            provider="deepseek",
            base_url="https://api.deepseek.com/v1",
            effort="off",
        )
        create = AsyncMock(side_effect=[
            Exception("400 Invalid value for reasoning_effort: 'none'"),
            self._fake_stream(),
            self._fake_stream(),
        ])
        client._client.chat.completions.create = create

        await client.chat_stream([Message(Role.USER, "hi")])
        self.assertNotIn("reasoning_effort", create.await_args_list[1].kwargs)
        self.assertFalse(client._reasoning_disabled)

        client.set_reasoning_effort("high")
        await client.chat_stream([Message(Role.USER, "next")])
        self.assertEqual(create.await_args_list[2].kwargs["reasoning_effort"], "high")

    async def test_context_override_forces_off_for_router_and_compact(self):
        client = self._build_client(
            ReasoningProfile(preset="reasoning_effort"),
            provider="deepseek",
            base_url="https://api.deepseek.com/v1",
            effort="max",
        )
        create = AsyncMock(side_effect=[self._fake_stream(), self._fake_stream()])
        client._client.chat.completions.create = create

        with use_reasoning_effort_override("off"):
            await client.chat_stream([Message(Role.USER, "route")])
        self.assertEqual(create.await_args_list[0].kwargs["reasoning_effort"], "none")

        await client.chat_stream([Message(Role.USER, "normal")])
        self.assertEqual(create.await_args_list[1].kwargs["reasoning_effort"], "max")

    async def test_coordinator_router_and_compact_use_off_override(self):
        cfg = Config(
            default_reasoning_effort="max",
            models={
                "ds": ModelProfile(
                    name="ds",
                    provider="deepseek",
                    api_key_ref="env:TEST_KEY",
                    base_url="https://api.deepseek.com/v1",
                    model_name="deepseek-reasoner",
                )
            },
            role_configs={"fast": RoleConfig(role="fast", use_model="ds")},
        )
        seen_efforts: list[str | None] = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(os, "environ", os.environ | {"TEST_KEY": "sk-dummy-1234"}),
            patch("hydra_code.orchestration.coordinator.create_client") as mock_create,
        ):
            from hydra_code.reasoning import get_reasoning_effort_override

            fake_client = MagicMock()

            async def fake_stream(**_kwargs):
                seen_efforts.append(get_reasoning_effort_override())
                return Message(
                    Role.ASSISTANT,
                    content='{"complexity":"simple","domain":"coding","intent":"qa","strategy":"single","reason":"ok"}',
                )

            fake_client.chat_stream = fake_stream
            fake_client.aclose = AsyncMock()
            mock_create.return_value = fake_client

            coord = DynamicCoordinator(cfg, tmp, interactive=False)
            with redirect_stdout(StringIO()):
                await coord._analyze_request("你好")

            session = ChatSession(cfg, tmp, interactive=False)
            session.messages = [Message(Role.SYSTEM, "sys"), Message(Role.USER, "a"), Message(Role.ASSISTANT, "b")]
            await session.compact_conversation()

        self.assertEqual(seen_efforts, ["off", "off"])


class ReasoningCLITests(unittest.TestCase):
    def test_completer_and_prompt_tag(self):
        cfg = Config(
            models={
                "m1": ModelProfile(
                    name="m1",
                    provider="openai",
                    base_url="https://x.test/v1",
                    model_name="m1",
                    reasoning_values={"deep_24k": 24000},
                )
            }
        )
        completer = HydraCompleter(Path("."), cfg)
        top = [t for t, _, _ in completer.iter_suggestions("/think ")]
        for expected in ("default", "off", "low", "medium", "high", "xhigh", "max", "deep_24k", "reset", "opus", "fast"):
            self.assertIn(expected, top)
        role_sub = [t for t, _, _ in completer.iter_suggestions("/think opus ")]
        self.assertIn("deep_24k", role_sub)
        model_sub = [t for t, _, _ in completer.iter_suggestions("/model ")]
        self.assertIn("think", model_sub)
        self.assertIn("role-think", model_sub)

        prompt_text = build_prompt_message("auto", reasoning_tag="思考:按角色(2)", no_color=True)
        self.assertIn("思考:按角色(2)", prompt_text)

    def test_cli_think_invalid_arg_returns_json_exit_2(self):
        buf = StringIO()
        with (
            patch("sys.argv", ["hydra", "--output-format", "json", "--think", "badrole=high", "task"]),
            patch("sys.stdout", buf),
        ):
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
        self.assertEqual(ctx.exception.code, 2)
        payload = json.loads(buf.getvalue().strip())
        self.assertFalse(payload["ok"])
        self.assertIn("--think", payload["error"])

    def test_cli_think_model_and_role_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            home_dir = Path(tmp) / "home"
            home_dir.mkdir()
            cfg = Config(
                models={
                    "ds": ModelProfile(
                        name="ds",
                        provider="deepseek",
                        api_key_ref="env:TEST_KEY",
                        base_url="https://api.deepseek.com/v1",
                        model_name="deepseek-chat",
                    )
                },
                role_configs={"fast": RoleConfig(role="fast", use_model="ds")},
            )
            with patch.object(os, "environ", os.environ | {"HYDRA_HOME": str(home_dir), "TEST_KEY": "sk-test-1234"}):
                session = ChatSession(cfg, tmp, interactive=False)
                cli._handle_model_think_command(cfg, session, ["ds", "preset", "custom"])
                cli._handle_model_think_command(cfg, session, ["ds", "field", "extra_body.thinking"])
                cli._handle_model_think_command(cfg, session, ["ds", "set", "deep_16k", '{"type":"enabled","budget_tokens":16384}'])
                self.assertEqual(cfg.models["ds"].reasoning_preset, "custom")
                self.assertEqual(cfg.models["ds"].reasoning_field, "extra_body.thinking")
                self.assertEqual(cfg.models["ds"].reasoning_values["deep_16k"]["budget_tokens"], 16384)
                cli._apply_think_spec(session, "high,fast=deep_16k")
                self.assertEqual(session.reasoning_effort, "high")
                self.assertEqual(session.role_reasoning_efforts["fast"], "deep_16k")
                self.assertEqual(session.get_reasoning_prompt_tag(), "思考:按角色(1)")
                cli._handle_model_think_command(cfg, session, ["ds", "del", "deep_16k"])
                self.assertNotIn("deep_16k", cfg.models["ds"].reasoning_values)

    def test_gpt6_preset_inference(self):
        self.assertEqual(infer_reasoning_preset("openai", "https://example.test/v1", "gpt-6.3-astra"), "reasoning_effort")


class ClientSelfHealingAndStreamRetryTests(IsolatedAsyncioTestCase):
    async def test_param_and_message_400_self_healing(self):
        import httpx

        client = OpenAICompatibleClient(
            api_key="sk-secret-value-1234",
            base_url="https://example.test/v1",
            model_name="custom-m",
            provider="openai",
            reasoning_effort="high",
        )
        seen_kwargs: list[dict] = []

        async def fake_create(**kwargs):
            seen_kwargs.append(json.loads(json.dumps(kwargs)))
            n = len(seen_kwargs)
            if n == 1:
                raise RuntimeError("400 参数错误: 不支持思考模式 with tools")
            if n == 2:
                raise RuntimeError("400 invalid temperature must be 1.0")
            if n == 3:
                raise RuntimeError("400 missing reasoning_content in assistant message")
            if n == 4:
                raise RuntimeError("400 field content is required on assistant tool_calls")
            return "ok"

        client._client = MagicMock()
        client._client.chat.completions.create = AsyncMock(side_effect=fake_create)
        res = await client._create_with_retry(
            {
                "model": "custom-m",
                "temperature": 0.0,
                "extra_body": {"enable_thinking": True},
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "c1", "content": "ok"},
                ],
            },
            reasoning_meta={
                "effective_effort": "high",
                "field": "extra_body.enable_thinking",
                "top_keys": [],
                "extra_keys": ["enable_thinking"],
                "from_override": False,
            },
        )
        self.assertEqual(res, "ok")
        self.assertNotIn("extra_body", seen_kwargs[1])
        self.assertNotIn("temperature", seen_kwargs[2])
        self.assertEqual(seen_kwargs[3]["messages"][1]["reasoning_content"], "")
        self.assertEqual(seen_kwargs[4]["messages"][1]["content"], "")
        await client.aclose()

        # 慢请求本身耗时不应提前消耗 max_retry_elapsed 退避预算
        client2 = OpenAICompatibleClient("sk-secret", "https://example.test/v1", "m")
        client2.max_retry_elapsed = 2.0
        client2.retry_delays = (0.01,)
        client2._client = MagicMock()
        client2._client.chat.completions.create = AsyncMock(
            side_effect=[httpx.ReadTimeout("slow"), "recovered"]
        )
        self.assertEqual(await client2._create_with_retry({"model": "m", "messages": []}), "recovered")
        await client2.aclose()

    async def test_delta_reasoning_none_delta_and_worker_midstream_retry(self):
        import httpx

        client = OpenAICompatibleClient("sk-secret", "https://example.test/v1", "m")
        client.retry_delays = (0.0,)
        calls = 0

        def make_chunk(delta):
            return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

        async def broken_then_ok():
            nonlocal calls
            calls += 1
            if calls == 1:
                yield make_chunk(None)
                yield make_chunk(SimpleNamespace(content="partial", reasoning="alt-think", reasoning_content=None, tool_calls=None))
                raise httpx.RemoteProtocolError("peer closed")
            yield make_chunk(None)
            yield make_chunk(SimpleNamespace(content="final", reasoning="alt-rc", reasoning_content=None, tool_calls=None))

        client._create_with_retry = AsyncMock(side_effect=lambda *a, **k: broken_then_ok())

        def worker_cb(_c):
            pass

        worker_cb._retry_safe = True
        msg = await client.chat_stream(messages=[Message(Role.USER, "go")], on_content=worker_cb)
        self.assertEqual(calls, 2)
        self.assertEqual(msg.content, "final")
        self.assertEqual(msg.reasoning_content, "alt-rc")
        await client.aclose()
