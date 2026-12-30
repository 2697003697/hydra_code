"""Offline regression tests for single-model, Auto, Leader and Parallel stability."""

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

from hydra_code import config as config_module
from hydra_code import memory as memory_module
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.config import Config
from hydra_code.orchestration import coordinator as coordinator_module
from hydra_code.orchestration import parallel as parallel_module
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.leader import LeaderCollaborator
from hydra_code.orchestration.parallel import ParallelCollaborator
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import MoveFileTool, ReadFileTool, WriteFileTool
from hydra_code.ui import ui


def reply(content=None, *calls):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls))


def write(name, call_id=None):
    return ToolCall(call_id or f"write-{name}", "write_file", {"file_path": name, "content": name})


def make_agent(role, *responses, max_tokens=None):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = responses
    return ModelAgent(role, role.value, client, max_tokens), client.chat_stream


class StabilityBase(IsolatedAsyncioTestCase):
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

    def add_agent(self, role, *responses, max_tokens=None):
        agent, stream = make_agent(role, *responses, max_tokens=max_tokens)
        self.session.coordinator.agents[role] = agent
        return stream


class SingleModelTests(StabilityBase):
    async def test_long_history_keeps_system_prompt_and_full_current_tool_result(self):
        (self.root / "big.txt").write_text("x" * 3000, encoding="utf-8")
        self.session.config.role_configs["fast"].context_window = 32_768
        system = self.session.messages[0]
        self.session.messages.append(Message(Role.USER, "old huge request " + "h" * 30000))
        self.session.messages.append(Message(Role.ASSISTANT, "old huge answer"))
        for i in range(5):
            self.session.messages.append(Message(Role.USER, f"question {i}"))
            self.session.messages.append(
                Message(Role.ASSISTANT, f"answer {i}", reasoning_content="private thoughts")
            )
        stream = self.add_agent(
            ModelRole.FAST,
            reply(None, ToolCall("r1", "read_file", {"file_path": "big.txt"})),
            reply("done"),
        )
        self.session.set_mode("fast")
        await self.session.process_message("read it")

        self.assertEqual(stream.await_count, 2)
        sent = stream.await_args_list[1].kwargs["messages"]
        self.assertIs(sent[0], system)
        self.assertFalse(any("old huge" in (m.content or "") for m in sent))
        self.assertTrue(any(m.content == "answer 4" for m in sent))
        self.assertTrue(all(m.reasoning_content is None for m in sent if m.content == "answer 4"))
        tool_results = [m for m in sent if m.role == Role.TOOL]
        self.assertEqual(len(tool_results), 1)
        self.assertGreaterEqual(len(tool_results[0].content), 3000)
        self.assertNotIn("已截断", tool_results[0].content)

    async def test_empty_reply_is_not_recorded(self):
        stream = self.add_agent(ModelRole.FAST, Message(role=Role.ASSISTANT, content=None))
        self.session.set_mode("fast")
        before = len(self.session.messages)
        await self.session.process_message("hello")
        self.assertEqual(stream.await_count, 1)
        self.assertEqual(len(self.session.messages), before + 1)  # only the user message
        self.assertEqual(Message(role=Role.USER, content=None).to_dict()["content"], "")
        self.assertNotIn("content", Message(
            role=Role.ASSISTANT, tool_calls=[ToolCall("a", "x", {})]
        ).to_dict())

    async def test_switching_modes_does_not_change_saved_single_model_flag(self):
        self.session.set_mode("leader")
        self.assertTrue(self.session.config.single_model_mode)


class TruncatedToolArgumentsTests(StabilityBase):
    async def test_truncated_arguments_are_rejected_without_prompt(self):
        def chunk(arguments):
            function = SimpleNamespace(name="write_file", arguments=arguments)
            call = SimpleNamespace(index=0, id="c1", function=function)
            delta = SimpleNamespace(content=None, reasoning_content=None, tool_calls=[call])
            return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

        async def fake_stream():
            yield chunk('{"file_path": "a.txt", "content": "abc')

        client = OpenAICompatibleClient("key", "https://test.invalid", "model")
        client._client = MagicMock()
        client._client.chat.completions.create = AsyncMock(return_value=fake_stream())
        message = await client.chat_stream(messages=[Message(Role.USER, "x")])

        call = message.tool_calls[0]
        self.assertEqual(call.arguments, {})
        self.assertTrue(call.parse_error)

        self.registry.auto_approve = False
        with patch.object(ui, "confirm_tool", new=AsyncMock(return_value=True)) as confirm:
            result = await self.registry.execute(call, str(self.root), "fast")
        self.assertFalse(result.success)
        self.assertIn("未执行", result.error)
        confirm.assert_not_awaited()
        self.assertFalse((self.root / "a.txt").exists())


class LeaderTests(StabilityBase):
    def leader(self, *agents, **kwargs):
        return LeaderCollaborator(
            {agent.role: agent for agent in agents}, self.registry, str(self.root), **kwargs
        )

    async def test_text_only_replies_stop_after_two_rounds(self):
        agent, stream = make_agent(ModelRole.OPUS, reply("plan A"), reply("plan B"))
        result = await self.leader(agent).execute("do it")
        self.assertEqual(result, "plan B")
        self.assertEqual(stream.await_count, 2)
        messages = stream.await_args_list[1].kwargs["messages"]
        self.assertTrue(any(m.role == Role.USER and "请继续" in m.content for m in messages))

    async def test_model_error_ends_the_run_immediately(self):
        agent, stream = make_agent(ModelRole.OPUS, RuntimeError("boom"))
        result = await self.leader(agent).execute("do it")
        self.assertIn("调用失败", result)
        self.assertIn("boom", result)
        self.assertEqual(stream.await_count, 1)

    async def test_delegation_tools_only_offered_with_workers(self):
        agent, stream = make_agent(ModelRole.OPUS, reply("任务完成"))
        await self.leader(agent).execute("do it")
        names = [t.name for t in stream.await_args.kwargs["tools"]]
        self.assertNotIn("delegate_task", names)
        self.assertNotIn("review_task", names)

        agent, stream = make_agent(ModelRole.OPUS, reply("任务完成"))
        worker, _ = make_agent(ModelRole.PRO)
        await self.leader(agent, worker).execute("do it")
        names = [t.name for t in stream.await_args.kwargs["tools"]]
        self.assertIn("delegate_task", names)

    async def test_token_and_temperature_settings_are_passed(self):
        agent, stream = make_agent(ModelRole.OPUS, reply("任务完成"), max_tokens=1234)
        await self.leader(agent, max_tokens=999, temperature=0.3).execute("x")
        self.assertEqual(stream.await_args.kwargs["max_tokens"], 1234)
        self.assertEqual(stream.await_args.kwargs["temperature"], 0.3)

        agent, stream = make_agent(ModelRole.OPUS, reply("任务完成"))
        await self.leader(agent, max_tokens=999).execute("x")
        self.assertEqual(stream.await_args.kwargs["max_tokens"], 999)

    async def test_failed_worker_is_reported_as_failed(self):
        delegate = ToolCall("d", "delegate_task", {"worker_role": "pro", "task_description": "work"})
        leader, _ = make_agent(ModelRole.OPUS, reply(None, delegate), reply("任务完成"))
        worker, _ = make_agent(ModelRole.PRO, RuntimeError("worker down"))
        collaborator = self.leader(leader, worker)
        await collaborator.execute("x")
        self.assertEqual(collaborator.tasks["task_1"].status, "failed")


class ParallelTests(StabilityBase):
    async def test_roles_are_remapped_and_unscheduled_modules_still_run(self):
        plan = {
            "modules": [
                {"name": "a", "role": "sonnet"},  # not configured -> pro
                {"name": "b", "role": "fast"},
                {"name": "c", "role": "opus"},
            ],
            "execution_order": ["a"],  # flat order; b and c are never scheduled
        }
        pro, pro_stream = make_agent(ModelRole.PRO, reply(None, write("a.txt")), reply("a done"))
        fast, fast_stream = make_agent(ModelRole.FAST, reply(None, write("b.txt")), reply("b done"))
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply(None, write("c.txt")),
            reply("c done"),
            reply("summary"),
        )
        collaborator = ParallelCollaborator(
            {ModelRole.PRO: pro, ModelRole.FAST: fast, ModelRole.OPUS: opus},
            self.registry, str(self.root), max_tokens=777,
        )
        result = await collaborator.execute("build")

        self.assertEqual(result, "summary")
        for name in ("a.txt", "b.txt", "c.txt"):
            self.assertEqual((self.root / name).read_text(encoding="utf-8"), name)
        self.assertEqual(pro_stream.await_count, 2)
        self.assertEqual(fast_stream.await_args.kwargs["max_tokens"], 777)
        self.assertEqual(opus_stream.await_count, 4)

    async def test_no_agents_returns_message_instead_of_crashing(self):
        collaborator = ParallelCollaborator({}, self.registry, str(self.root))
        self.assertIn("没有可用", await collaborator.execute("build"))

    async def test_duplicate_module_names_are_made_unique(self):
        plan = {"modules": [{"name": "m", "role": "pro"}, {"name": "m", "role": "pro"}]}
        pro, _ = make_agent(
            ModelRole.PRO, reply(json.dumps(plan)),
            reply("one"), reply("two"), reply("summary"),
        )
        collaborator = ParallelCollaborator({ModelRole.PRO: pro}, self.registry, str(self.root))
        await collaborator.execute("build")
        self.assertEqual([m.name for m in collaborator.architecture.modules], ["m", "m_2"])
        self.assertTrue(all(t.status.value == "completed" for t in collaborator.tasks.values()))


class AutoModeTests(StabilityBase):
    async def test_simple_answer_is_printed_once(self):
        marker = "UNIQUE-ANSWER-123"

        async def stream(**kwargs):
            callback = kwargs.get("on_content")
            if callback and not kwargs.get("tools"):
                callback('{"complexity": "simple"}')
                return reply('{"complexity": "simple"}')
            if callback:
                callback(marker)
            return reply(marker)

        agent, chat_stream = make_agent(ModelRole.FAST)
        chat_stream.side_effect = stream
        self.session.coordinator.agents[ModelRole.FAST] = agent
        self.session.set_mode("auto")
        await self.session.process_message("hi")
        self.assertEqual(self.output.getvalue().count(marker), 1)


class TokenCountTests(TestCase):
    def test_encoder_failure_is_cached_and_falls_back(self):
        with (
            patch.object(memory_module, "_encoder", None),
            patch.object(memory_module, "_encoder_failed", False),
            patch.object(memory_module, "_has_local_cl100k_cache", return_value=True),
            patch.object(memory_module.tiktoken, "get_encoding", side_effect=RuntimeError("offline")) as get,
        ):
            self.assertEqual(memory_module.count_tokens("abcdef"), 3)
            self.assertEqual(memory_module.count_tokens("xy"), 1)
            self.assertEqual(memory_module.count_tokens(""), 0)
            memory = memory_module.ConversationMemory()
            memory.add_message(memory_module.MessageType.USER, "你好")
            get.assert_called_once()


class JsonExtractionTests(TestCase):
    def test_extract_json_skips_invalid_blocks_and_handles_braces_in_strings(self):
        for fn in (coordinator_module._extract_json, parallel_module._extract_json):
            with self.subTest(fn=fn.__module__):
                sample = (
                    "说明 {not json} 结束\n"
                    "```\nplain code block\n```\n"
                    '前导 {"note": "unclosed { brace \\" quote", "complexity": "simple"}'
                )
                parsed = json.loads(fn(sample))
                self.assertEqual(parsed["complexity"], "simple")
                self.assertIn("{", parsed["note"])

                fenced = '```\nnot json\n```\n```json\n{"ok": true}\n```'
                self.assertEqual(json.loads(fn(fenced)), {"ok": True})


class StreamEdgeCaseTests(StabilityBase):
    async def test_stream_tool_calls_handle_none_index_and_duplicate_or_empty_ids(self):
        def make_chunk(index, call_id, name, arguments):
            function = SimpleNamespace(name=name, arguments=arguments)
            call = SimpleNamespace(index=index, id=call_id, function=function)
            delta = SimpleNamespace(content=None, reasoning_content=None, tool_calls=[call])
            return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

        async def fake_stream():
            yield make_chunk(None, "dup", "list_directory", '{"path": ')
            yield make_chunk(None, "dup", "", '"."}')
            yield make_chunk(1, "dup", "list_directory", '{"path": "."}')
            yield make_chunk(2, "", "list_directory", '{"path": "."}')

        client = OpenAICompatibleClient("key", "https://test.invalid", "model")
        client._client = MagicMock()
        client._client.chat.completions.create = AsyncMock(return_value=fake_stream())
        message = await client.chat_stream(messages=[Message(Role.USER, "x")])

        ids = [tc.id for tc in message.tool_calls]
        self.assertEqual(len(ids), 3)
        self.assertTrue(all(ids))
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(message.tool_calls[0].arguments, {"path": "."})
        self.assertIsNone(message.tool_calls[0].parse_error)


class MarkupSafetyAndEmptyReplyTests(StabilityBase):
    async def test_markup_like_errors_do_not_crash_single_leader_or_parallel(self):
        bad = "bad [/red] [/html] [invalid] text"
        stream = self.add_agent(ModelRole.FAST, RuntimeError(bad))
        self.session.set_mode("fast")
        await self.session.process_message("hi")
        self.assertEqual(stream.await_count, 1)

        monitor = ui.create_leader_monitor(f"opus {bad}", 5)
        monitor.set_phase(f"phase {bad}")
        from rich.console import Console
        Console(file=StringIO(), force_terminal=False).print(monitor)

        pro, _ = make_agent(ModelRole.PRO, RuntimeError(bad))
        collaborator = ParallelCollaborator({ModelRole.PRO: pro}, self.registry, str(self.root))
        result = await collaborator.execute("build")
        self.assertIn("架构设计失败", result)
        self.assertIn("[invalid]", result)

    async def test_leader_empty_reply_does_not_create_consecutive_user_messages(self):
        agent, stream = make_agent(ModelRole.OPUS, reply(""), reply(""))
        result = await LeaderCollaborator({ModelRole.OPUS: agent}, self.registry, str(self.root)).execute("do it")
        self.assertEqual(result, "Leader 未给出结果。")
        self.assertEqual(stream.await_count, 2)
        sent = stream.await_args_list[1].kwargs["messages"]
        for prev, curr in zip(sent, sent[1:]):
            self.assertFalse(prev.role == Role.USER and curr.role == Role.USER)

    async def test_auto_non_streamed_final_answer_is_still_printed_once(self):
        marker = "NON-STREAMED-999"
        agent, chat_stream = make_agent(
            ModelRole.FAST,
            reply('{"complexity": "simple"}'),
            reply(marker),
        )
        self.session.coordinator.agents[ModelRole.FAST] = agent
        self.session.set_mode("auto")
        await self.session.process_message("hi")
        self.assertEqual(self.output.getvalue().count(marker), 1)


class ParallelStabilityExtraTests(StabilityBase):
    async def test_design_api_error_fails_fast_without_execution_or_integration(self):
        pro, pro_stream = make_agent(ModelRole.PRO)
        opus, opus_stream = make_agent(ModelRole.OPUS, RuntimeError("quota exceeded"))
        collaborator = ParallelCollaborator(
            {ModelRole.PRO: pro, ModelRole.OPUS: opus}, self.registry, str(self.root)
        )
        result = await collaborator.execute("build")
        self.assertIn("架构设计失败", result)
        self.assertIn("quota exceeded", result)
        self.assertEqual(opus_stream.await_count, 1)
        self.assertEqual(pro_stream.await_count, 0)

    async def test_empty_module_response_fails_and_triggers_repair(self):
        plan = {"modules": [{"name": "a", "role": "fast"}], "execution_order": [["a"]]}
        pro, _ = make_agent(ModelRole.PRO)
        fast, fast_stream = make_agent(ModelRole.FAST, reply(None))
        opus, opus_stream = make_agent(
            ModelRole.OPUS, reply(json.dumps(plan)), reply("analysis"), reply("repaired"), reply("summary")
        )
        collaborator = ParallelCollaborator(
            {ModelRole.PRO: pro, ModelRole.FAST: fast, ModelRole.OPUS: opus},
            self.registry, str(self.root),
        )
        result = await collaborator.execute("build")
        self.assertEqual(result, "summary")
        self.assertEqual(fast_stream.await_count, 1)
        self.assertEqual(opus_stream.await_count, 4)
        self.assertEqual(collaborator.tasks["module_0"].result, "a 修复成功")

    async def test_planner_and_integrator_prefer_sonnet_over_fast(self):
        plan = {"modules": [{"name": "a", "role": "fast"}], "execution_order": [["a"]]}
        fast, fast_stream = make_agent(ModelRole.FAST, reply("fast done"))
        sonnet, sonnet_stream = make_agent(
            ModelRole.SONNET, reply(json.dumps(plan)), reply("summary")
        )
        collaborator = ParallelCollaborator(
            {ModelRole.FAST: fast, ModelRole.SONNET: sonnet}, self.registry, str(self.root)
        )
        result = await collaborator.execute("build")
        self.assertEqual(result, "summary")
        self.assertEqual(fast_stream.await_count, 1)
        self.assertEqual(sonnet_stream.await_count, 2)


class ConfigAndToolBoundaryTests(IsolatedAsyncioTestCase):
    def test_parse_config_handles_null_models_and_role_entries(self):
        cfg = config_module.parse_config({"models": None, "roles": {"fast": None, "pro": "m1"}})
        self.assertEqual(cfg.models, {})
        self.assertEqual(cfg.role_configs["pro"].use_model, "m1")
        self.assertIsNone(cfg.role_configs["fast"].model_name)
        self.assertEqual(config_module.parse_config(None).default_work_mode, "fast")

    def test_config_defaults_validation_clean_save_and_chinese_sample(self):
        # 默认值统一为单模型模式，且不再兼容旧的 chat、default_role、language、verbose 与 .aicli
        self.assertTrue(config_module.Config().single_model_mode)
        self.assertTrue(config_module.parse_config({}).single_model_mode)
        self.assertFalse(hasattr(config_module.Config(), "verbose"))
        self.assertFalse(hasattr(config_module.Config(), "default_role"))
        self.assertFalse(hasattr(config_module.Config(), "language"))
        self.assertFalse(hasattr(config_module.Config(), "_chat_inherited"))
        self.assertEqual(
            set(config_module.Config().role_configs.keys()),
            {"fast", "pro", "sonnet", "opus"},
        )

        # 非法字段安全回退，旧字段 default_role / language / verbose / chat 均被忽略
        bad = config_module.parse_config({
            "default_role": "opus",
            "max_tokens": "abc",
            "temperature": 9.9,
            "language": "en",
            "auto_approve": "not-bool",
            "verbose": True,
            "roles": {"chat": "legacy"},
        })
        self.assertEqual(bad.default_work_mode, "fast")
        self.assertEqual(bad.max_tokens, 4096)
        self.assertEqual(bad.temperature, 0.0)
        self.assertFalse(bad.auto_approve)
        self.assertNotIn("chat", bad.role_configs)

        # 保存时仅写出有效四角色中已配置的项，不含 chat、空角色、default_role、language 与 verbose
        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            legacy = Path(root) / ".aicli"
            legacy.write_text("language: en\n", encoding="utf-8")
            self.assertEqual(config_module.get_config_path(), Path(root) / ".hydra-code")

            cfg = config_module.parse_config({
                "models": {
                    "m1": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "m1"}
                },
                "roles": {"fast": "m1"},
            })
            config_module.save_config(cfg)
            saved_text = (Path(root) / ".hydra-code").read_text(encoding="utf-8")
            self.assertNotIn("chat:", saved_text)
            self.assertNotIn("opus:", saved_text)
            self.assertNotIn("default_role:", saved_text)
            self.assertNotIn("language:", saved_text)
            self.assertNotIn("verbose:", saved_text)

            # 示例配置为中文且不含误导性的 anthropic 示例
            (Path(root) / ".hydra-code").unlink()
            config_module.create_sample_config()
            sample = (Path(root) / ".hydra-code").read_text(encoding="utf-8")
            self.assertIn("配置文件", sample)
            self.assertNotIn("anthropic", sample.lower())

    async def test_file_tools_guard_offset_missing_content_and_empty_move(self):
        with TemporaryDirectory() as root:
            target = Path(root) / "sample.txt"
            target.write_text("line1\nline2\nline3\n", encoding="utf-8")

            read_result = await ReadFileTool().execute({"file_path": "sample.txt", "offset": 10}, root)
            self.assertTrue(read_result.success)
            self.assertIn("共 3 行", read_result.output)
            self.assertIn("超出范围", read_result.output)

            write_result = await WriteFileTool().execute({"file_path": "sample.txt"}, root)
            self.assertFalse(write_result.success)
            self.assertEqual(target.read_text(encoding="utf-8"), "line1\nline2\nline3\n")

            move_result = await MoveFileTool().execute({"source": "", "destination": "b.txt"}, root)
            self.assertFalse(move_result.success)
