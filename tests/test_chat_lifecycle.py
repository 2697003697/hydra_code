"""会话恢复、临时规划以及当前轮上下文的边界回归。"""

import asyncio
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from hydra_code import cli, session_store, stats
from hydra_code.chat import ChatSession
from hydra_code.clients.base import Message, Role, TokenUsage, ToolCall, ToolDefinition
from hydra_code.config import Config
from hydra_code.orchestration.roles import ModelRole
from hydra_code.web.server import WorkbenchState
from tests.test_mode_stability import make_agent, reply


class ChatLifecycleTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = Config()
        self.session = ChatSession(self.cfg, str(self.root), interactive=False)
        self.addAsyncCleanup(self.session.aclose)
        encoder = patch("hydra_code.memory._get_encoder")
        encoder.start().return_value.encode.side_effect = list
        self.addCleanup(encoder.stop)
        stats.reset_session_stats()
        self.addCleanup(stats.reset_session_stats)

    def set_fast(self, *responses):
        agent, stream = make_agent(ModelRole.FAST, *responses)
        self.session.coordinator.agents = {ModelRole.FAST: agent}
        return stream

    async def test_plan_error_skips_cli_confirmation_and_execution(self):
        self.session.permission_mode = "auto"
        self.set_fast(RuntimeError("planner offline"))
        with (
            patch.object(cli, "_create_session", return_value=self.session),
            patch.object(cli.Prompt, "ask", side_effect=["/plan task", "/exit"]),
            patch.object(cli.ui, "confirm_plan_execution", new=AsyncMock()) as confirm,
            patch.object(self.session, "process_message", new=AsyncMock()) as execute,
            redirect_stdout(StringIO()) as out,
        ):
            await cli.run_interactive(self.cfg, working_dir=self.root)
        self.assertIn("planner offline", out.getvalue())
        confirm.assert_not_awaited()
        execute.assert_not_awaited()
        self.assertEqual(self.session.permission_mode, "auto")

    async def test_incomplete_plan_is_not_returned_as_success(self):
        self.session.max_turns = 1
        self.session.permission_mode = "auto"
        for result in (reply("   "), reply("draft", ToolCall("r1", "list_directory", {}))):
            with self.subTest(content=result.content):
                self.session.last_response = "previous response"
                self.set_fast(result)
                await self.session.generate_plan("task")
                self.assertTrue(self.session.last_error)
                self.assertEqual(self.session.last_response, "")
                self.assertEqual(self.session.permission_mode, "auto")

    async def test_cancelled_plan_restores_mode(self):
        self.session.permission_mode = "auto"
        self.set_fast(asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await self.session.generate_plan("task")
        self.assertEqual(self.session.permission_mode, "auto")

    async def test_budget_counts_ephemeral_prompt_and_skips_oversized_summary(self):
        role = self.cfg.role_configs["fast"]
        role.max_tokens = 600
        role.context_window = 1600
        self.session.messages = [
            Message(Role.SYSTEM, "sys"),
            Message(Role.USER, "old"),
            Message(Role.ASSISTANT, "x" * 500),
            Message(Role.USER, "current"),
        ]
        self.session.memory.summaries = ["s" * 2000]
        self.assertEqual(len(self.session._get_compact_messages()), 4)
        prompt = "n" * 300
        result = self.session._get_compact_messages(pending_nudge=prompt)
        self.assertEqual([m.content for m in result], ["sys", "current", prompt])
        self.assertEqual(self.session.messages[-1].content, "current")

    async def test_excess_user_input_fails_before_request(self):
        stream = self.set_fast(reply("unreachable"))
        self.cfg.role_configs["fast"].context_window = 1024
        self.session.messages = [Message(Role.SYSTEM, "sys")]
        with redirect_stdout(StringIO()):
            await self.session.process_message("x" * 1200)
        self.assertIn("上下文窗口", self.session.last_error)
        stream.assert_not_awaited()
        self.assertEqual(self.session.usage.turn.total_calls, 0)

    async def test_tool_budget_shares_margin_and_caps_output(self):
        stream = self.set_fast(reply("ok"))
        self.cfg.role_configs["fast"].context_window = 2048
        self.cfg.max_tokens = 1024
        self.session.messages = [Message(Role.SYSTEM, "sys")]
        normal = self.session._get_history_token_budget()
        self.assertEqual(self.session._get_history_token_budget(tool_tokens=80), normal)
        tools = [ToolDefinition("read", "x" * 790, {"type": "object"})]
        with (
            patch.object(self.session.coordinator.tool_registry, "get_all_definitions", return_value=tools),
            redirect_stdout(StringIO()),
        ):
            await self.session.process_message("a" * 900)
        sent = stream.await_args.kwargs
        tool_size = len(json.dumps([t.to_dict() for t in tools], separators=(",", ":")))
        self.assertGreater(tool_size, 2048 // 4)
        message_size = sum(self.session._message_tokens(m) for m in sent["messages"])
        self.assertLessEqual(message_size + tool_size + sent["max_tokens"], 2048)
        self.assertGreater(sent["max_tokens"], 0)

    async def test_single_model_keeps_request_when_recent_tool_result_exceeds_window(self):
        self.cfg.role_configs["fast"].context_window = 2048
        stream = self.set_fast(reply("done"))
        self.session.messages = [
            Message(Role.SYSTEM, "sys"),
            Message(Role.USER, "original task"),
            reply(None, ToolCall("r", "read_file", {})),
            Message(Role.TOOL, "x" * 5000, tool_call_id="r"),
        ]
        with (
            patch.object(self.session.coordinator.tool_registry, "get_all_definitions", return_value=[]),
            redirect_stdout(StringIO()),
            self.session.usage.activate(),
        ):
            await self.session._process_single_model()
        self.assertIsNone(self.session.last_error)
        sent = stream.await_args.kwargs
        self.assertEqual(sent["messages"][1].content, "original task")
        self.assertEqual(sent["messages"][-1].tool_call_id, "r")
        self.assertIn("截断", sent["messages"][-1].content)
        self.assertEqual(len(self.session.messages[3].content), 5000)
        self.assertLessEqual(
            sum(map(self.session._message_tokens, sent["messages"])) + sent["max_tokens"], 2048
        )

    async def test_oversized_plan_fails_before_stream_and_preserves_permission(self):
        self.cfg.role_configs["fast"].context_window = 2048
        self.session.permission_mode = "auto"
        stream = self.set_fast(reply("unreachable"))
        text = await self.session.generate_plan("x" * 4096)
        self.assertIn("上下文窗口", text)
        self.assertEqual(self.session.permission_mode, "auto")
        self.assertEqual(self.session.usage.session.total_calls, 0)
        stream.assert_not_awaited()

    async def test_concurrent_workbenches_keep_usage_prices_and_lifecycle_separate(self):
        def workbench(price, tokens):
            config = Config()
            config.role_configs["fast"].input_price_per_1m = price
            state = WorkbenchState(config, self.root)
            self.addAsyncCleanup(state.aclose)
            agent, stream = make_agent(ModelRole.FAST)

            async def respond(**kwargs):
                await asyncio.sleep(0)
                return Message(Role.ASSISTANT, "ok", usage=TokenUsage(tokens, 10))

            stream.side_effect = respond
            state.session.coordinator.agents[ModelRole.FAST] = agent
            return state

        stats.record_call("pro")
        left = workbench(1, 1000)
        right = workbench(2, 2000)
        with (
            patch.object(session_store, "get_sessions_dir", return_value=self.root / "sessions"),
            redirect_stdout(StringIO()),
        ):
            await asyncio.gather(left.session.process_message("a"), right.session.process_message("b"))
            for state, tokens, cost in ((left, 1010, 0.001), (right, 2010, 0.004)):
                snapshot = state.get_session_snapshot()
                self.assertIsNone(state.session.last_error)
                self.assertEqual(snapshot["stats"]["total_calls"], 1)
                self.assertEqual(snapshot["stats"]["total_tokens"], tokens)
                self.assertEqual(snapshot["stats"]["estimated_cost"], {"USD": cost})
                self.assertEqual(snapshot["turn_stats"], snapshot["stats"])

            original = left.get_session_snapshot()["stats"]
            saved_id = left.session.session_id
            self.assertIsNotNone(left.session.save_to_store())
            await right.session.process_message("c")
            left.session.clear_history()
            self.assertEqual(left.get_session_snapshot()["stats"]["total_calls"], 0)
            self.assertTrue(left.session.load_from_store(saved_id)[0])
            self.assertEqual(left.get_session_snapshot()["stats"], original)
            self.assertEqual(left.get_session_snapshot()["turn_stats"]["total_calls"], 0)
            self.assertEqual(right.get_session_snapshot()["stats"]["total_calls"], 2)
            self.assertEqual(right.get_session_snapshot()["turn_stats"]["total_calls"], 1)
            self.assertEqual(stats.get_session_stats().calls_by_role, {"pro": 1})

    async def test_resume_restores_per_role_usage_and_legacy_starts_at_zero(self):
        self.session.messages.append(Message(Role.USER, "first"))
        with self.session.usage.activate(), patch.object(session_store, "get_sessions_dir", return_value=self.root / "sessions"):
            stats.record_call("fast")
            stats.record_usage("fast", TokenUsage(25, 10, cached_tokens=8, estimated=True))
            stats.record_call("pro")
            original = stats.get_session_stats().to_dict()
            self.assertIsNotNone(self.session.save_to_store())
            stats.record_call("opus")
            self.assertFalse(self.session.load_from_store("missing")[0])
            self.assertEqual(stats.get_session_stats().total_calls, 3)
            self.assertTrue(self.session.load_from_store(self.session.session_id)[0])
            self.assertEqual(stats.get_session_stats().to_dict(), original)
            self.assertEqual(stats.get_stats().total_calls, 0)
            session_store.save_session("legacy", {"working_dir": str(self.root), "messages": []})
            self.assertTrue(self.session.load_from_store("legacy")[0])
            self.assertEqual(stats.get_session_stats().total_calls, 0)

    async def test_zero_history_budget_does_not_trigger_bogus_auto_compact(self):
        self.set_fast(reply("ok"))
        self.cfg.auto_compact = True
        self.cfg.role_configs["fast"].context_window = 1024
        self.cfg.role_configs["fast"].max_tokens = 1024
        self.session.messages = [
            Message(Role.SYSTEM, "sys"),
            Message(Role.USER, "u1"),
            Message(Role.ASSISTANT, "a1"),
            Message(Role.USER, "u2"),
            Message(Role.ASSISTANT, "a2"),
        ]
        self.assertEqual(self.session._get_history_token_budget("fast"), 0)
        with (
            patch.object(self.session, "_is_interactive", return_value=True),
            patch.object(self.session.coordinator.tool_registry, "get_all_definitions", return_value=[]),
            patch.object(self.session, "compact_conversation", new=AsyncMock()) as compact,
            patch("hydra_code.chat.ui.print_turn_footer") as footer,
            redirect_stdout(StringIO()),
        ):
            await self.session.process_message("hi")
        compact.assert_not_awaited()
        footer.assert_called_once()
        self.assertEqual(footer.call_args.kwargs.get("extra", ""), "")
