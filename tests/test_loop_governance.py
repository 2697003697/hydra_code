"""Offline regression tests for tiered loop governance and Leader ask_user clarification."""

import os
import unicodedata
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, create_autospec, patch

from rich.console import Console

from hydra_code import cli
from hydra_code import config as config_module
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.config import Config, parse_config
from hydra_code.orchestration.coordinator import DynamicCoordinator, ModelAgent
from hydra_code.orchestration.leader import LeaderCollaborator
from hydra_code.orchestration.loop_guard import (
    DEFAULT_NON_INTERACTIVE_MAX_TURNS,
    LoopDetector,
    resolve_max_turns,
)
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import ToolRegistry, get_default_tools
from hydra_code.ui import console as ui_console, ui


def reply(content=None, *calls):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls))


def make_agent(role, *responses):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = list(responses)
    return ModelAgent(role, role.value, client), client.chat_stream


class ConfigMaxTurnsTests(TestCase):
    def test_max_turns_defaults_validation_and_clean_save(self):
        self.assertEqual(Config().max_turns, 0)
        self.assertEqual(parse_config({}).max_turns, 0)
        for bad in (-5, "abc", True, None):
            self.assertEqual(parse_config({"max_turns": bad}).max_turns, 0)
        self.assertEqual(parse_config({"max_turns": 25}).max_turns, 25)

        self.assertIsNone(resolve_max_turns(0, interactive=True))
        self.assertEqual(resolve_max_turns(0, interactive=False), DEFAULT_NON_INTERACTIVE_MAX_TURNS)
        self.assertEqual(resolve_max_turns(12, interactive=True), 12)
        self.assertEqual(resolve_max_turns(12, interactive=False), 12)

        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            cfg0 = parse_config({})
            config_module.save_config(cfg0)
            saved0 = (Path(root) / ".hydra-code").read_text(encoding="utf-8")
            self.assertNotIn("max_turns:", saved0)

            cfg30 = parse_config({"max_turns": 30})
            config_module.save_config(cfg30)
            saved30 = (Path(root) / ".hydra-code").read_text(encoding="utf-8")
            self.assertIn("max_turns: 30", saved30)


class LoopDetectorTests(TestCase):
    def test_repeat_ping_pong_all_failed_and_reset(self):
        det = LoopDetector()
        same = [ToolCall("c", "list_directory", {"path": "."})]
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "warn")
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "halt")

        # 产生实质写变更会重置 _warned，以便后续新循环仍先软纠偏
        det.reset_after_user_guidance()
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "warn")
        other = [ToolCall("w", "write_file", {"file_path": "a.txt", "content": "1"})]
        self.assertEqual(det.record_turn(other, any_succeeded=True, any_mutated=True)[0], "ok")
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det.record_turn(same, any_succeeded=True, any_mutated=False)[0], "warn")

        # A-B-A-B ping-pong 检测
        det_pp = LoopDetector()
        a = [ToolCall("a", "read_file", {"file_path": "a.py"})]
        b = [ToolCall("b", "read_file", {"file_path": "b.py"})]
        self.assertEqual(det_pp.record_turn(a, any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det_pp.record_turn(b, any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det_pp.record_turn(a, any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det_pp.record_turn(b, any_succeeded=True, any_mutated=False)[0], "warn")

        # 连续 4 轮工具全失败
        det_fail = LoopDetector()
        for i in range(3):
            call = [ToolCall(f"f{i}", "read_file", {"file_path": f"missing_{i}.py"})]
            self.assertEqual(det_fail.record_turn(call, any_succeeded=False, any_mutated=False)[0], "ok")
        call4 = [ToolCall("f3", "read_file", {"file_path": "missing_3.py"})]
        self.assertEqual(det_fail.record_turn(call4, any_succeeded=False, any_mutated=False)[0], "warn")


class LeaderLoopAndAskUserTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        encoder = patch("hydra_code.memory._get_encoder")
        encoder.start().return_value.encode.side_effect = list
        self.addCleanup(encoder.stop)
        capture = redirect_stdout(StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        self.registry = ToolRegistry(auto_approve=True)
        for tool in get_default_tools():
            self.registry.register(tool)

    def make_leader(self, *agents, **kwargs):
        return LeaderCollaborator(
            {agent.role: agent for agent in agents},
            self.registry,
            str(self.root),
            **kwargs,
        )

    async def test_interactive_leader_exceeds_15_rounds_and_monitor_omits_denominator(self):
        for i in range(18):
            (self.root / f"f{i}.txt").write_text(f"content-{i}", encoding="utf-8")
        responses = [
            reply(None, ToolCall(f"r{i}", "read_file", {"file_path": f"f{i}.txt"}))
            for i in range(18)
        ] + [reply(None, ToolCall("fin", "finish_task", {"summary": "all-18-done"}))]
        opus, opus_stream = make_agent(ModelRole.OPUS, *responses)

        result = await self.make_leader(opus, interactive=True).execute("read all")
        self.assertEqual(result, "all-18-done")
        self.assertEqual(opus_stream.await_count, 19)

        monitor = ui.create_leader_monitor("opus", None)
        monitor.update_round(18, None)
        buf = StringIO()
        Console(file=buf, width=80, force_terminal=False).print(monitor)
        out = buf.getvalue()
        self.assertIn("第 18 轮", out)
        self.assertNotIn("18/", out)

    async def test_non_interactive_leader_defaults_50_and_respects_explicit_cap(self):
        opus, _ = make_agent(ModelRole.OPUS)
        default_leader = self.make_leader(opus, interactive=False)
        self.assertEqual(default_leader.max_steps, DEFAULT_NON_INTERACTIVE_MAX_TURNS)

        capped_responses = [
            reply(None, ToolCall(f"r{i}", "list_directory", {"path": f"." if i == 0 else "sub"}))
            for i in range(5)
        ]
        opus_cap, opus_stream = make_agent(ModelRole.OPUS, *capped_responses)
        res = await self.make_leader(opus_cap, interactive=False, max_steps=3).execute("loop")
        self.assertIn("最大轮数 (3)", res)
        self.assertEqual(opus_stream.await_count, 3)

    async def test_ask_user_is_leader_only_and_handles_interactive_vs_non_interactive(self):
        # 有 Worker 时：ask_user 仅出现在 Leader 工具列表，不出现在 Worker 工具列表
        ask_call = ToolCall("a1", "ask_user", {
            "question": "使用网页还是 Pygame？",
            "options": ["单文件网页", "Pygame"],
            "default_assumption": "单文件网页",
        })
        delegate = ToolCall("d1", "delegate_task", {
            "worker_role": "fast", "task_description": "实现", "target_files": ["index.html"],
        })
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(None, ask_call),
            reply(None, delegate),
            reply(None, ToolCall("fin", "finish_task", {"summary": "clarified-done"})),
        )
        fast, fast_stream = make_agent(ModelRole.FAST, reply("done"))

        with patch.object(ui, "ask_user", new=AsyncMock(return_value="Pygame")) as mock_ask:
            res = await self.make_leader(opus, fast, interactive=True).execute("写贪吃蛇")
        self.assertEqual(res, "clarified-done")
        mock_ask.assert_awaited_once()
        leader_tools = {t.name for t in opus_stream.await_args_list[0].kwargs["tools"]}
        worker_tools = {t.name for t in fast_stream.await_args.kwargs["tools"]}
        self.assertIn("ask_user", leader_tools)
        self.assertNotIn("ask_user", worker_tools)
        round2_tool_msgs = [
            m.content for m in opus_stream.await_args_list[1].kwargs["messages"]
            if m.role == Role.TOOL and m.tool_call_id == "a1"
        ]
        self.assertIn("Pygame", round2_tool_msgs[0])

        # 无 Worker 时 Leader 仍拥有 ask_user；非交互模式不阻塞并返回默认方案提示
        solo, solo_stream = make_agent(
            ModelRole.OPUS,
            reply(None, ask_call),
            reply(None, ToolCall("fin", "finish_task", {"summary": "auto-default"})),
        )
        with patch.object(ui, "ask_user", new=AsyncMock()) as mock_ask_non:
            res_non = await self.make_leader(solo, interactive=False).execute("写贪吃蛇")
        self.assertEqual(res_non, "auto-default")
        mock_ask_non.assert_not_awaited()
        solo_tools = {t.name for t in solo_stream.await_args_list[0].kwargs["tools"]}
        self.assertIn("ask_user", solo_tools)
        fallback_msg = [
            m.content for m in solo_stream.await_args_list[1].kwargs["messages"]
            if m.role == Role.TOOL and m.tool_call_id == "a1"
        ][0]
        self.assertIn("非交互模式", fallback_msg)
        self.assertIn("单文件网页", fallback_msg)

    async def test_leader_loop_warn_guide_finish_only_and_non_interactive_halt(self):
        same = ToolCall("s", "list_directory", {"path": "."})

        # 交互模式下第 3 次注入 [环路预警]，第 4 次触发干预选择 finish -> 第 5 轮仅暴露 finish_task
        opus_fin, stream_fin = make_agent(
            ModelRole.OPUS,
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, ToolCall("fin", "finish_task", {"summary": "wrapped-up"})),
        )
        with patch.object(ui, "prompt_loop_intervention", new=AsyncMock(return_value=("finish", ""))) as mock_iv:
            res = await self.make_leader(opus_fin, interactive=True).execute("stuck")
        self.assertEqual(res, "wrapped-up")
        mock_iv.assert_awaited_once()
        round4_msgs = stream_fin.await_args_list[3].kwargs["messages"]
        self.assertTrue(any("[环路预警]" in (m.content or "") for m in round4_msgs if m.role == Role.USER))
        round5_tools = [t.name for t in stream_fin.await_args_list[4].kwargs["tools"]]
        self.assertEqual(round5_tools, ["finish_task"])

        # 交互模式选择 guide 后，用户补充指示进入下一轮
        opus_g, stream_g = make_agent(
            ModelRole.OPUS,
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, ToolCall("fin", "finish_task", {"summary": "guided-done"})),
        )
        with patch.object(ui, "prompt_loop_intervention", new=AsyncMock(return_value=("guide", "改读 README.md"))):
            res_g = await self.make_leader(opus_g, interactive=True).execute("stuck")
        self.assertEqual(res_g, "guided-done")
        r5_msgs = stream_g.await_args_list[4].kwargs["messages"]
        self.assertTrue(any("改读 README.md" in (m.content or "") for m in r5_msgs if m.role == Role.USER))

        # 非交互模式第 4 次重复自动停止
        opus_ni, stream_ni = make_agent(
            ModelRole.OPUS,
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, same),
        )
        res_ni = await self.make_leader(opus_ni, interactive=False).execute("stuck")
        self.assertIn("已自动停止", res_ni)
        self.assertEqual(stream_ni.await_count, 4)


class SingleModelAndAutoLoopTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        encoder = patch("hydra_code.memory._get_encoder")
        encoder.start().return_value.encode.side_effect = list
        self.addCleanup(encoder.stop)
        capture = redirect_stdout(StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    async def test_single_model_exceeds_20_turns_and_transient_warning_and_finish(self):
        for i in range(22):
            (self.root / f"s{i}.txt").write_text(f"v{i}", encoding="utf-8")
        session = ChatSession(Config(auto_approve=True), str(self.root), interactive=True)
        responses = [
            reply(None, ToolCall(f"r{i}", "read_file", {"file_path": f"s{i}.txt"}))
            for i in range(22)
        ] + [reply("single-22-ok")]
        agent, stream = make_agent(ModelRole.FAST, *responses)
        session.coordinator.agents[ModelRole.FAST] = agent
        session.set_mode("fast")
        await session.process_message("读完 22 个文件")
        self.assertEqual(stream.await_count, 23)

        # 软纠偏不写入 session.messages；二级干预 finish 时传 tools=[]
        session2 = ChatSession(Config(auto_approve=True), str(self.root), interactive=True)
        same = ToolCall("dup", "list_directory", {"path": "."})
        agent2, stream2 = make_agent(
            ModelRole.FAST,
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply("已收尾"),
        )
        session2.coordinator.agents[ModelRole.FAST] = agent2
        session2.set_mode("fast")
        with patch.object(ui, "prompt_loop_intervention", new=AsyncMock(return_value=("finish", ""))):
            await session2.process_message("检查目录")
        self.assertEqual(stream2.await_count, 5)
        r4_sent = stream2.await_args_list[3].kwargs["messages"]
        self.assertTrue(any("[环路预警]" in (m.content or "") for m in r4_sent))
        self.assertFalse(any("[环路预警]" in (m.content or "") for m in session2.messages))
        self.assertEqual(stream2.await_args_list[4].kwargs["tools"], [])

        # 非交互模式触发二级停滞时设置 last_error 并停止
        session3 = ChatSession(Config(auto_approve=True), str(self.root), interactive=False)
        agent3, stream3 = make_agent(
            ModelRole.FAST,
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, same),
        )
        session3.coordinator.agents[ModelRole.FAST] = agent3
        session3.set_mode("fast")
        await session3.process_message("检查目录")
        self.assertEqual(stream3.await_count, 4)
        self.assertIsNotNone(session3.last_error)
        self.assertIn("循环", session3.last_error)

    async def test_quick_response_exceeds_20_turns_and_halts_non_interactively(self):
        for i in range(22):
            (self.root / f"q{i}.txt").write_text(f"v{i}", encoding="utf-8")
        with patch("hydra_code.orchestration.coordinator.create_client"):
            coord = DynamicCoordinator(Config(auto_approve=True), str(self.root))
        responses = [
            reply(None, ToolCall(f"r{i}", "read_file", {"file_path": f"q{i}.txt"}))
            for i in range(22)
        ] + [reply("quick-22-ok")]
        fast, stream = make_agent(ModelRole.FAST, *responses)
        coord.agents = {ModelRole.FAST: fast}
        res = await coord._quick_response("读取", interactive=True)
        self.assertEqual(res, "quick-22-ok")
        self.assertEqual(stream.await_count, 23)

        same = ToolCall("dup", "list_directory", {"path": "."})
        fast2, stream2 = make_agent(
            ModelRole.FAST,
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, same),
        )
        coord.agents = {ModelRole.FAST: fast2}
        res_halt = await coord._quick_response("重复", interactive=False)
        self.assertIn("已自动停止", res_halt)
        self.assertEqual(stream2.await_count, 4)


class UIInteractionAndCLITests(IsolatedAsyncioTestCase):
    async def test_ui_ask_user_and_loop_intervention_inputs_and_no_ambiguous_chars(self):
        box_chars = set("┌┐└┘├┤┬┴┼─│╭╮╰╯")

        def assert_clean(text: str):
            for line in text.splitlines():
                bad = [
                    ch for ch in line
                    if ch not in box_chars
                    and ord(ch) >= 128
                    and unicodedata.east_asian_width(ch) == "A"
                ]
                self.assertEqual(bad, [], f"输出含歧义宽度字符 {bad}: {line!r}")

        buf = StringIO()
        with (
            patch.object(ui_console, "input", side_effect=["", "2", "自定义方案"]),
            patch.object(ui_console, "print", side_effect=lambda *a, **k: Console(file=buf, width=100, force_terminal=False).print(*a, **k)),
        ):
            r_default = await ui.ask_user("opus", "选型“方案”？", options=["A", "B"], default_assumption="A")
            r_opt = await ui.ask_user("opus", "选型？", options=["A", "B"])
            r_free = await ui.ask_user("opus", "补充说明？")
        self.assertIn("A", r_default)
        self.assertEqual(r_opt, "B")
        self.assertEqual(r_free, "自定义方案")
        assert_clean(buf.getvalue())

        buf2 = StringIO()
        with (
            patch.object(ui_console, "input", side_effect=["", "s", "q", "先查配置"]),
            patch.object(ui_console, "print", side_effect=lambda *a, **k: Console(file=buf2, width=100, force_terminal=False).print(*a, **k)),
        ):
            self.assertEqual(await ui.prompt_loop_intervention("opus", 10, "重复“调用”", "调用 10 次"), ("continue", ""))
            self.assertEqual(await ui.prompt_loop_intervention("opus", 10, "重复"), ("finish", ""))
            self.assertEqual(await ui.prompt_loop_intervention("opus", 10, "重复"), ("abort", ""))
            self.assertEqual(await ui.prompt_loop_intervention("opus", 10, "重复"), ("guide", "先查配置"))
        assert_clean(buf2.getvalue())

    def test_cli_max_turns_does_not_mutate_config_and_rejects_negative(self):
        with (
            TemporaryDirectory() as root,
            patch.object(Path, "home", return_value=Path(root)),
            patch.object(os, "environ", os.environ | {"HYDRA_TEST_KEY": "test-key"}),
        ):
            cfg = parse_config({
                "working_directory": root,
                "single_model_mode": True,
                "roles": {"fast": "m1"},
                "models": {"m1": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "m1"}},
            })
            cli.save_config(cfg)
            seen = {}

            async def fake_run_once(config, working_dir, auto_approve, prompt, *, max_turns=None):
                seen["config_max_turns"] = config.max_turns
                seen["arg_max_turns"] = max_turns
                return 0

            with (
                patch("sys.argv", ["hydra", "--max-turns", "12", "hello"]),
                patch("sys.stdin", StringIO("")),
                patch.object(cli, "_run_once", side_effect=fake_run_once),
                redirect_stdout(StringIO()),
            ):
                cli.main()
            self.assertEqual(seen, {"config_max_turns": 0, "arg_max_turns": 12})

            with (
                patch("sys.argv", ["hydra", "--max-turns", "-1", "hello"]),
                redirect_stdout(StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    cli.main()
            self.assertEqual(ctx.exception.code, 2)
