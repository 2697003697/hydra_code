"""Offline regression tests for P0 capabilities and matured Auto / Parallel modes."""

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import httpx2
import openai

from hydra_code import stats
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, TokenUsage, ToolCall
from hydra_code.codebase import WorkHistory
from hydra_code.config import Config
from hydra_code.memory import ConversationMemory
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.parallel import ParallelCollaborator
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import EditFileTool, ToolRegistry, get_default_tools
from hydra_code.ui import ui


def reply(content=None, *calls, usage=None):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls), usage=usage)


def write_call(call_id, name, content="ok"):
    return ToolCall(call_id, "write_file", {"file_path": name, "content": content})


def make_agent(role, *responses):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = responses
    return ModelAgent(role, role.value, client), client.chat_stream


def _api_response(status_code: int) -> httpx2.Response:
    return httpx2.Response(
        status_code,
        request=httpx2.Request("POST", "https://test.invalid/v1/chat/completions"),
    )


class UsageAndRetryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        stats.reset_stats()
        encoder = patch("hydra_code.memory._get_encoder")
        encoder.start().return_value.encode.side_effect = list
        self.addCleanup(encoder.stop)

    async def test_stream_usage_cached_tokens_and_stats_summary(self):
        def content_chunk(text):
            delta = SimpleNamespace(content=text, reasoning_content=None, tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

        def usage_chunk(prompt, completion, cached):
            details = SimpleNamespace(cached_tokens=cached)
            usage = SimpleNamespace(
                prompt_tokens=prompt,
                completion_tokens=completion,
                prompt_tokens_details=details,
            )
            return SimpleNamespace(choices=[], usage=usage)

        async def fake_stream():
            yield content_chunk("hello")
            yield usage_chunk(120, 30, 80)

        client = OpenAICompatibleClient("key", "https://test.invalid", "model")
        client._client = MagicMock()
        create = AsyncMock(return_value=fake_stream())
        client._client.chat.completions.create = create

        msg = await client.chat_stream([Message(Role.USER, "hi")])
        self.assertEqual(msg.content, "hello")
        self.assertEqual(msg.usage, TokenUsage(120, 30, 80, estimated=False))
        self.assertEqual(create.await_args.kwargs["stream_options"], {"include_usage": True})

        stats.record_call("fast")
        stats.record_usage("fast", msg.usage)
        summary = stats.get_stats().get_summary()
        self.assertIn("输入 120 / 输出 30 / 总计 150", summary)
        self.assertIn("缓存命中 80", summary)
        self.assertIn("fast: 1次", summary)

    async def test_stream_options_400_falls_back_and_estimates_usage(self):
        async def fake_stream():
            delta = SimpleNamespace(content="world!", reasoning_content=None, tool_calls=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

        client = OpenAICompatibleClient("key", "https://test.invalid", "model")
        client.retry_delays = (0.0, 0.0)
        client._client = MagicMock()
        create = AsyncMock(side_effect=[
            Exception("400 Invalid parameter: stream_options is not supported"),
            fake_stream(),
        ])
        client._client.chat.completions.create = create

        msg = await client.chat_stream([Message(Role.USER, "hello")])
        self.assertEqual(create.await_count, 2)
        self.assertNotIn("stream_options", create.await_args_list[1].kwargs)
        self.assertFalse(client._supports_stream_options)
        self.assertTrue(msg.usage.estimated)
        self.assertGreater(msg.usage.total_tokens, 0)

    async def test_retry_on_429_succeeds_and_401_fails_immediately(self):
        async def fake_stream():
            delta = SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

        client = OpenAICompatibleClient("key", "https://test.invalid", "model")
        client.retry_delays = (0.0, 0.0)
        client._client = MagicMock()
        rate_err = openai.RateLimitError("rate limited", response=_api_response(429), body=None)
        create = AsyncMock(side_effect=[rate_err, fake_stream()])
        client._client.chat.completions.create = create

        msg = await client.chat_stream([Message(Role.USER, "hi")])
        self.assertEqual(msg.content, "ok")
        self.assertEqual(create.await_count, 2)

        auth_err = openai.AuthenticationError("bad key", response=_api_response(401), body=None)
        create_auth = AsyncMock(side_effect=[auth_err])
        client._client.chat.completions.create = create_auth
        with self.assertRaises(Exception) as ctx:
            await client.chat_stream([Message(Role.USER, "hi")])
        self.assertIn("bad key", str(ctx.exception))
        self.assertEqual(create_auth.await_count, 1)


class EditUniquenessAndDiffTests(IsolatedAsyncioTestCase):
    async def test_edit_file_requires_unique_match_unless_replace_all(self):
        with TemporaryDirectory() as root:
            target = Path(root) / "dup.py"
            target.write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")

            denied = await EditFileTool().execute(
                {"file_path": "dup.py", "old_content": "x = 1", "new_content": "x = 9"},
                root,
            )
            self.assertFalse(denied.success)
            self.assertIn("2 处", denied.error)
            self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\ny = 2\nx = 1\n")

            replaced = await EditFileTool().execute(
                {
                    "file_path": "dup.py",
                    "old_content": "x = 1",
                    "new_content": "x = 9",
                    "replace_all": True,
                },
                root,
            )
            self.assertTrue(replaced.success)
            self.assertEqual(target.read_text(encoding="utf-8"), "x = 9\ny = 2\nx = 9\n")

    def test_confirm_panel_renders_diff_for_edit_and_overwrite(self):
        with TemporaryDirectory() as root:
            target = Path(root) / "a.txt"
            target.write_text("alpha\nbeta\n", encoding="utf-8")
            buf = StringIO()
            with redirect_stdout(buf), patch.object(ui, "print_confirm", return_value=True):
                ui._ask_tool("fast", "edit_file", {
                    "file_path": "a.txt", "old_content": "alpha", "new_content": "ALPHA",
                }, root)
                ui._ask_tool("fast", "write_file", {
                    "file_path": "a.txt", "content": "alpha\ngamma\n",
                }, root)
            text = buf.getvalue()
            self.assertIn("变更预览", text)
            self.assertIn("-alpha", text)
            self.assertIn("+ALPHA", text)
            self.assertIn("-beta", text)
            self.assertIn("+gamma", text)


class AutoAndParallelMaturedTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        encoder = patch("hydra_code.memory._get_encoder")
        encoder.start().return_value.encode.side_effect = list
        self.addCleanup(encoder.stop)
        self.output = StringIO()
        capture = redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        self.session = ChatSession(Config(auto_approve=True), workdir.name)
        self.registry = self.session.coordinator.tool_registry

    async def test_auto_routes_silently_uses_lightweight_simple_keeps_history_and_supports_parallel(self):
        # Create a source file to prove Simple mode does NOT inline full source contents.
        (self.root / "big_module.py").write_text("SENTINEL_FULL_SOURCE = 12345\n", encoding="utf-8")
        self.session.messages.append(Message(Role.USER, "prior question"))
        self.session.messages.append(Message(Role.ASSISTANT, "prior answer"))

        route_json = '{"complexity":"simple","domain":"coding","intent":"modify","strategy":"single","reason":"ok"}'
        fast, fast_stream = make_agent(
            ModelRole.FAST,
            reply(route_json, usage=TokenUsage(50, 20)),
            reply(None, write_call("w1", "note.txt", "hi"), usage=TokenUsage(100, 10)),
            reply("all set", usage=TokenUsage(120, 15)),
        )
        self.session.coordinator.agents[ModelRole.FAST] = fast
        self.session.set_mode("auto")
        await self.session.process_message("create note")

        out = self.output.getvalue()
        self.assertNotIn(route_json, out)
        self.assertIn("Tokens:", out)
        self.assertEqual(self.session.memory.files_created, ["note.txt"])

        router_prompt = fast_stream.await_args_list[0].kwargs["messages"][0].content
        self.assertIn("上下文提示", router_prompt)
        simple_msgs = fast_stream.await_args_list[1].kwargs["messages"]
        self.assertNotIn("SENTINEL_FULL_SOURCE", simple_msgs[0].content)
        self.assertNotIn("## 文件内容", simple_msgs[0].content)
        self.assertTrue(any(m.content == "prior answer" for m in simple_msgs))

        # Auto strategy="parallel" dispatches directly to ParallelCollaborator with domain.
        parallel_route = '{"complexity":"complex","domain":"content","intent":"new","strategy":"parallel","reason":"chapters"}'
        fast2, _ = make_agent(ModelRole.FAST, reply(parallel_route))
        pro2, _ = make_agent(ModelRole.PRO)
        opus2, opus2_stream = make_agent(
            ModelRole.OPUS,
            reply(json.dumps({"modules": [{"name": "ch1", "role": "opus", "target_files": ["ch1.md"]}]})),
            reply("ch1 done"),
            reply("final report"),
        )
        self.session.coordinator.agents = {
            ModelRole.FAST: fast2, ModelRole.PRO: pro2, ModelRole.OPUS: opus2,
        }
        await self.session.process_message("撰写多章节技术报告")
        self.assertEqual(self.session.coordinator.phase, "parallel")
        planner_msgs = opus2_stream.await_args_list[0].kwargs["messages"]
        self.assertIn("content", planner_msgs[0].content)
        self.assertIn("创作需求", planner_msgs[1].content)
        self.assertIn("可用角色", planner_msgs[1].content)

    async def test_parallel_splits_conflicting_files_records_ledger_and_runs_single_integration(self):
        history = WorkHistory()
        memory = ConversationMemory()
        plan = {
            "modules": [
                {"name": "m1", "role": "fast", "target_files": ["shared.py"]},
                {"name": "m2", "role": "pro", "target_files": ["shared.py"]},
            ],
            "execution_order": [["m1", "m2"]],
        }
        pro, _ = make_agent(ModelRole.PRO, reply("m2 done"))
        fast, fast_stream = make_agent(
            ModelRole.FAST,
            reply(None, write_call("wf", "shared.py", "v1")),
            reply("m1 done"),
        )
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("integrated final report"),
        )

        collaborator = ParallelCollaborator(
            {ModelRole.PRO: pro, ModelRole.FAST: fast, ModelRole.OPUS: opus},
            self.registry, str(self.root),
            work_history=history, memory=memory,
        )
        result = await collaborator.execute("build")

        self.assertEqual(result, "integrated final report")
        self.assertEqual(collaborator.architecture.execution_order, [["m1"], ["m2"]])
        self.assertEqual(history.files_created, ["shared.py"])
        self.assertEqual(memory.files_created, ["shared.py"])
        self.assertEqual(opus_stream.await_count, 2)

        # Structured collaboration tools are provided to workers and documented in static SYSTEM prefix.
        fast_sys_prompt = fast_stream.await_args_list[0].kwargs["messages"][0].content
        fast_tools = {t.name for t in fast_stream.await_args_list[0].kwargs["tools"]}
        self.assertIn("share_discovery", fast_tools)
        self.assertIn("request_help", fast_tools)
        self.assertIn("share_discovery", fast_sys_prompt)
        self.assertIn("request_help", fast_sys_prompt)

        # Objective ledger is forwarded to the integrator.
        integrator_prompt = opus_stream.await_args_list[1].kwargs["messages"][1].content
        self.assertIn("[客观执行账单]", integrator_prompt)
        self.assertIn("shared.py", integrator_prompt)
