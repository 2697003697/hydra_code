"""Offline regression tests for tiered loop governance and Leader ask_user clarification."""

import asyncio
import os
import re
import unicodedata
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, create_autospec, patch

from rich.console import Console

from hydra_code import cli, session_store
from hydra_code import config as config_module
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.config import Config, parse_config
from hydra_code.orchestration.coordinator import DynamicCoordinator, ModelAgent
from hydra_code.orchestration.leader import LeaderCollaborator, SubTask
from hydra_code.orchestration.loop_guard import (
    DEFAULT_NON_INTERACTIVE_MAX_TURNS,
    DEFAULT_QUIET_POLL_THRESHOLD,
    DEFAULT_RECENT_HISTORY_SIZE,
    LoopDetector,
    resolve_max_turns,
)
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import ReadFileTool, ToolRegistry, get_default_tools
from hydra_code.ui import console as ui_console, ui


def reply(content=None, *calls):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls))


def make_agent(role, *responses):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = list(responses)
    return ModelAgent(role, role.value, client), client.chat_stream


def make_paged_file(root):
    # 每行含显示行号共 100 字符，7,800 字符的预算下每页仅 78 行。
    (root / "ai.js").write_text(
        "".join(f"// {i:04d} " + "x" * 84 + "\n" for i in range(1, 2001)), encoding="utf-8"
    )


def page_call(i, offset, limit=500):
    return ToolCall(f"page-{i}", "read_file", {"file_path": "ai.js", "offset": offset, "limit": limit})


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

    def test_short_and_long_page_cycles(self):
        # 3 步循环：第 6 轮预警，第 7 轮停止
        det_cycle3 = LoopDetector()
        c_calls = [
            [ToolCall("a", "read_file", {"file_path": "app.js", "offset": 1})],
            [ToolCall("b", "read_file", {"file_path": "app.js", "offset": 200})],
            [ToolCall("c", "read_file", {"file_path": "app.js", "offset": 400})],
        ]
        results_3 = [
            det_cycle3.record_turn(c_calls[i % 3], any_succeeded=True, any_mutated=False)[0]
            for i in range(7)
        ]
        self.assertEqual(results_3, ["ok", "ok", "ok", "ok", "ok", "warn", "halt"])

        # 16 步分页循环：第 19 轮预警，第 20 轮停止
        det_cycle16 = LoopDetector()
        p_calls = [
            [ToolCall(f"p{i}", "read_file", {"file_path": "js/ai.js", "offset": i * 200 + 1, "limit": 200})]
            for i in range(16)
        ]
        results_16 = [
            det_cycle16.record_turn(p_calls[i % 16], any_succeeded=True, any_mutated=False)
            for i in range(20)
        ]
        self.assertTrue(all(action == "ok" for action, _ in results_16[:18]))
        self.assertEqual(results_16[18][0], "warn")
        self.assertIn("16 步", results_16[18][1])
        self.assertEqual(results_16[19][0], "halt")

    def test_non_adjacent_repeat_and_expiry(self):
        # 无变更期间非相邻重复调用
        det_non_adj = LoopDetector()
        t_a = [ToolCall("a", "search_code", {"pattern": "foo"})]
        t_b = [ToolCall("b", "search_code", {"pattern": "bar"})]
        t_c = [ToolCall("c", "search_code", {"pattern": "baz"})]
        seq_non_adj = [t_a, t_b, t_a, t_c, t_a]
        res_non_adj = [
            det_non_adj.record_turn(calls, any_succeeded=True, any_mutated=False)[0]
            for calls in seq_non_adj
        ]
        self.assertEqual(res_non_adj, ["ok", "ok", "ok", "ok", "warn"])

        # 旧调用和预警一起过期，后续的首次命中仍然先软纠偏。
        for i in range(DEFAULT_RECENT_HISTORY_SIZE):
            calls = [ToolCall(str(i), "search_code", {"pattern": f"other-{i}"})]
            self.assertEqual(det_non_adj.record_turn(calls, any_succeeded=True, any_mutated=False)[0], "ok")
        actions = [
            det_non_adj.record_turn(t_a, any_succeeded=True, any_mutated=False)[0]
            for _ in range(3)
        ]
        self.assertEqual(actions, ["ok", "ok", "warn"])

    def test_same_file_requires_consecutive_reads_without_new_lines(self):
        det_same = LoopDetector()
        res_same = [
            det_same.record_turn(
                [ToolCall(f"s{i}", "read_file", {"file_path": "js/big.js", "offset": i * 50 + 1, "limit": 50})],
                any_succeeded=True,
                any_mutated=False,
            )[0]
            for i in range(21)
        ]
        self.assertEqual(res_same, ["ok"] * 21)

        det = LoopDetector(same_file_read_threshold=3)

        def read(offset, limit):
            return det.record_turn(
                [ToolCall(str(offset), "read_file", {"file_path": "big.js", "offset": offset, "limit": limit})],
                any_succeeded=True, any_mutated=False,
            )[0]

        self.assertEqual(read(1, 50), "ok")
        self.assertEqual(read(48, 53), "ok")  # 交叠但向前推进到第 100 行
        self.assertEqual(read(2, 50), "ok")
        self.assertEqual(read(3, 50), "ok")
        det.record_turn([ToolCall("s", "search_code", {"pattern": "x"})], any_succeeded=True, any_mutated=False)
        self.assertEqual([read(i, 50) for i in range(4, 9)], ["ok", "ok", "ok", "warn", "halt"])

    def test_mutations_allow_rereads_but_keep_write_cycles(self):
        c_calls = [
            [ToolCall(str(i), "read_file", {"file_path": "app.js", "offset": i})]
            for i in (1, 200, 400)
        ]

        # 写变更清空读历史后重读不误报，但相同写操作的 A-B-A-B 往返仍被检测
        det_mut = LoopDetector()
        self.assertEqual(det_mut.record_turn(c_calls[0], any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det_mut.record_turn(c_calls[1], any_succeeded=True, any_mutated=False)[0], "ok")
        edit_a = [ToolCall("ea", "edit_file", {"file_path": "app.js", "old_content": "1", "new_content": "2"})]
        edit_b = [ToolCall("eb", "edit_file", {"file_path": "app.js", "old_content": "2", "new_content": "1"})]
        self.assertEqual(det_mut.record_turn(edit_a, any_succeeded=True, any_mutated=True)[0], "ok")
        self.assertEqual(det_mut.record_turn(c_calls[0], any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det_mut.record_turn(c_calls[1], any_succeeded=True, any_mutated=False)[0], "ok")
        self.assertEqual(det_mut.record_turn(c_calls[0], any_succeeded=True, any_mutated=False)[0], "ok")

        det_pp_mut = LoopDetector()
        self.assertEqual(det_pp_mut.record_turn(edit_a, any_succeeded=True, any_mutated=True)[0], "ok")
        self.assertEqual(det_pp_mut.record_turn(edit_b, any_succeeded=True, any_mutated=True)[0], "ok")
        self.assertEqual(det_pp_mut.record_turn(edit_a, any_succeeded=True, any_mutated=True)[0], "ok")
        self.assertEqual(det_pp_mut.record_turn(edit_b, any_succeeded=True, any_mutated=True)[0], "warn")

        cycle = [
            ToolCall(str(i), "edit_file", {
                "file_path": "a.txt", "old_content": before, "new_content": after,
            }) for i, (before, after) in enumerate(zip("ABC", "BCA"))
        ]
        detector = LoopDetector()
        actions = [
            detector.record_turn([cycle[i % 3]], any_succeeded=True, any_mutated=True)[0]
            for i in range(7)
        ]
        self.assertEqual(actions, ["ok"] * 5 + ["warn", "halt"])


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
        self.addAsyncCleanup(self.registry.aclose)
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

    async def test_256k_leader_preserves_read_results_beyond_60k_chars(self):
        from hydra_code.orchestration.leader import LEADER_CONTEXT_GUARD_CHARS

        # 多行文件避开单行 4000 字符截断，确保 12 份读取结果总计超过旧 60k 字符阈值
        for i in range(12):
            body = "\n".join(f"line-{i}-{j:03d}-" + ("a" * 80) for j in range(70))
            (self.root / f"page_{i}.txt").write_text(body, encoding="utf-8")
        responses = [
            reply(None, ToolCall(f"r{i}", "read_file", {"file_path": f"page_{i}.txt"}))
            for i in range(12)
        ] + [reply(None, ToolCall("fin", "finish_task", {"summary": "all-pages-kept"}))]
        opus, opus_stream = make_agent(ModelRole.OPUS, *responses)
        opus.context_window = 256_000

        result = await self.make_leader(opus, interactive=True).execute("read all pages")
        self.assertEqual(result, "all-pages-kept")
        # mock 记录的是原 list 引用，finish_task 回执也会被追加在末尾
        final_sent_msgs = opus_stream.await_args_list[-1].kwargs["messages"]
        read_msgs = [m for m in final_sent_msgs if m.role == Role.TOOL and m.tool_call_id != "fin"]
        self.assertEqual(len(read_msgs), 12)
        self.assertGreater(sum(len(m.content or "") for m in read_msgs), LEADER_CONTEXT_GUARD_CHARS)
        self.assertTrue(all("已为控制上下文长度而截断" not in (m.content or "") for m in read_msgs))

    async def test_leader_4_step_read_cycle_warns_then_halts(self):
        (self.root / "ai.js").write_text("\n".join(f"const l{i} = {i};" for i in range(600)), encoding="utf-8")
        page_calls = [
            ToolCall(f"p{i}", "read_file", {"file_path": "ai.js", "offset": i * 100 + 1, "limit": 100})
            for i in range(4)
        ]
        # 4 步一周期：第 7 轮（完成 4,5,6）命中预警，第 8 轮（完成 5,6,7）命中 halt
        responses = [reply(None, page_calls[i % 4]) for i in range(8)]
        opus, opus_stream = make_agent(ModelRole.OPUS, *responses)
        res = await self.make_leader(opus, interactive=False).execute("inspect ai.js")
        self.assertIn("已自动停止", res)
        self.assertEqual(opus_stream.await_count, 8)
        round8_msgs = opus_stream.await_args_list[7].kwargs["messages"]
        self.assertTrue(any("[环路预警]" in (m.content or "") for m in round8_msgs if m.role == Role.USER))

    async def test_worker_halts_early_on_repeated_tool_loop(self):
        delegate = ToolCall("d1", "delegate_task", {
            "worker_role": "fast",
            "task_description": "inspect",
            "target_files": ["README.md"],
        })
        same = ToolCall("dup", "list_directory", {"path": "."})
        opus, _ = make_agent(
            ModelRole.OPUS,
            reply(None, delegate),
            reply(None, ToolCall("fin", "finish_task", {"summary": "handled"})),
        )
        fast, fast_stream = make_agent(
            ModelRole.FAST,
            *[reply(None, same) for _ in range(10)],
        )
        leader = self.make_leader(opus, fast, interactive=False)
        res = await leader.execute("check workspace")
        self.assertEqual(res, "handled")
        self.assertEqual(fast_stream.await_count, 4)
        task = leader.tasks["task_1"]
        self.assertEqual(task.status, "failed")
        self.assertIn("检测到循环或停滞", task.history[-1].error)

    async def test_paging_uses_actual_page_boundaries_and_can_pass_twenty_pages(self):
        make_paged_file(self.root)
        tool = ReadFileTool()
        calls = []
        offset = 1
        for i in range(21):
            call = page_call(i, offset)
            result = await tool.execute(call.arguments, str(self.root))
            self.assertTrue(result.success, result.error)
            if calls:
                previous = int(re.search(r"上一页: offset=(\d+)", result.output)[1])
                self.assertEqual(previous, calls[-1].arguments["offset"])
            calls.append(call)
            following = int(re.search(r"下一页: offset=(\d+)", result.output)[1])
            self.assertEqual(result.metadata["read_range"], (offset, following - 1))
            self.assertEqual(following - offset, 78)
            offset = following
        responses = [reply(None, c) for c in calls]
        responses.append(reply(None, ToolCall("end", "finish_task", {"summary": "分页完成"})))
        opus, stream = make_agent(ModelRole.OPUS, *responses)
        result = await self.make_leader(opus, interactive=False).execute("逐页读取")
        self.assertEqual(result, "分页完成")
        self.assertEqual(stream.await_count, 22)
        self.assertFalse(any("[环路预警]" in (m.content or "") for m in stream.await_args.kwargs["messages"]))

    async def test_batch_fingerprint_uses_returned_pages_and_accepts_partial_progress(self):
        make_paged_file(self.root)
        (self.root / "b.txt").write_text("constant", encoding="utf-8")
        for advancing in (False, True):
            with self.subTest(advancing=advancing):
                batches = []
                for i in range(6):
                    a = page_call(i, 1 + (78 * i if advancing else 0), limit=500 + i)
                    b = ToolCall(f"b{i}", "read_file", {"file_path": "b.txt"})
                    batches.append(reply(None, *([a, b] if i % 2 else [b, a])))
                opus, stream = make_agent(
                    ModelRole.OPUS, *batches,
                    reply(None, ToolCall("end", "finish_task", {"summary": "已读完"})),
                )
                result = await self.make_leader(opus, interactive=False).execute("分批读取")
                if advancing:
                    self.assertEqual(result, "已读完")
                else:
                    self.assertIn("已自动停止", result)
                    self.assertEqual(stream.await_count, 4)

    async def test_noop_mutations_do_not_erase_read_history(self):
        make_paged_file(self.root)
        (self.root / "js").mkdir()
        tool = ToolCall("mkdir", "create_directory", {"directory_path": "js"})
        cycle = [page_call(0, 1), page_call(1, 79), tool]
        opus, stream = make_agent(ModelRole.OPUS, *[reply(None, cycle[i % 3]) for i in range(9)])
        leader = self.make_leader(opus, interactive=False)
        self.assertIn("已自动停止", await leader.execute("排查目录"))
        self.assertEqual(stream.await_count, 7)
        self.assertEqual(leader._mutation_count, 0)

        # 同内容写入、同内容替换和已有目录不产生新变更，正常修改仍有记录。
        for call, expected in [
            (ToolCall("w", "write_file", {"file_path": "x.txt", "content": "a"}), 1),
            (ToolCall("same", "write_file", {"file_path": "x.txt", "content": "a"}), 1),
            (ToolCall("edit", "edit_file", {"file_path": "x.txt", "old_content": "a", "new_content": "a"}), 1),
            (ToolCall("new", "edit_file", {"file_path": "x.txt", "old_content": "a", "new_content": "b"}), 2),
        ]:
            result = await leader._run_workspace_tool(call, "opus")
            self.assertTrue(result.success, result.error)
            self.assertEqual(leader._mutation_count, expected)

    async def test_leader_stops_repeated_file_versions_even_when_write_arguments_vary(self):
        # 真实写入的摘要有三种。调用参数每轮都在变化，不能仅靠参数指纹识别。
        calls = [
            ToolCall(str(i), "write_file", {"file_path": "cycle.txt", "content": "ABC"[i % 3], "note": i})
            for i in range(9)
        ]
        opus, stream = make_agent(ModelRole.OPUS, *[reply(None, call) for call in calls])
        leader = self.make_leader(opus, interactive=False)
        result = await leader.execute("检查反复写入")
        self.assertIn("3 步循环", result)
        self.assertEqual(stream.await_count, 7)
        self.assertEqual(leader._mutation_count, 7)
        self.assertEqual((self.root / "cycle.txt").read_text(encoding="utf-8"), "A")

    async def test_file_version_changes_and_read_metadata_stays_local(self):
        det = LoopDetector()
        for i in range(5):
            (self.root / "ai.js").write_text(str(i), encoding="utf-8")
            call = page_call(i, 1)
            res = await self.registry.execute(call, str(self.root), "opus")
            msg = res.to_message(call.id)
            self.assertTrue(msg.tool_metadata["file_digest"])
            self.assertNotIn("tool_metadata", msg.to_dict())
            self.assertNotIn("tool_metadata", session_store.serialize_message(msg))
            action, _ = det.record_turn([call], any_succeeded=True, any_mutated=False, tool_messages=[msg])
            self.assertEqual(action, "ok")

    async def test_poll_respects_progress_and_exit_code_including_quiet_jobs(self):
        manager = self.registry.get("check_command").job_manager
        for cursors, wait in [([1, 2, 3, 4], 0), ([0, 0, 0, 0], 0), ([0] * 13, 5)]:
            with self.subTest(cursors=cursors, wait=wait):
                states = []
                responses = []
                for i, cursor in enumerate(cursors):
                    finished = i == len(cursors) - 1
                    states.append({
                        "job_id": "job_test", "cursor": cursor, "elapsed_seconds": 5 * i,
                        "status": "exited" if finished else "running",
                        "exit_code": 0 if finished else None, "output": "",
                    })
                    responses.append(reply(None, ToolCall(
                        str(i), "check_command", {"job_id": "job_test", "wait_seconds": wait}
                    )))
                responses.append(reply(None, ToolCall("f", "finish_task", {"summary": "测试完成"})))
                opus, stream = make_agent(ModelRole.OPUS, *responses)
                with patch.object(manager, "wait_or_status", new=AsyncMock(side_effect=states)):
                    result = await self.make_leader(opus, interactive=False).execute("等待命令退出")
                self.assertEqual(result, "测试完成")
                self.assertEqual(stream.await_count, len(cursors) + 1)
                self.assertTrue(any("退出码: 0" in (m.content or "") for m in stream.await_args.kwargs["messages"]))

    async def test_polling_same_status_is_bounded_even_if_options_change(self):
        tool = self.registry.get("check_command")
        for wait, warn_at in [(0, 3), (5, DEFAULT_QUIET_POLL_THRESHOLD)]:
            detector = LoopDetector()
            actions = []
            states = [
                {"job_id": "job_test", "cursor": 10, "elapsed_seconds": i * 5, "status": "running",
                 "exit_code": None, "output": "old"}
                for i in range(warn_at + 1)
            ]
            with patch.object(tool.job_manager, "wait_or_status", new=AsyncMock(side_effect=states)):
                for i in range(warn_at + 1):
                    call = ToolCall(str(i), "check_command", {
                        "job_id": "job_test", "wait_seconds": wait, "tail_lines": i + 1,
                    })
                    res = await tool.execute(call.arguments, str(self.root))
                    actions.append(detector.record_turn(
                        [call], any_succeeded=res.success, any_mutated=False,
                        tool_messages=[res.to_message(call.id)],
                    )[0])
            self.assertEqual(actions, ["ok"] * (warn_at - 1) + ["warn", "halt"])

    async def test_other_worker_writes_do_not_reset_reader(self):
        make_paged_file(self.root)
        fast, stream = make_agent(
            ModelRole.FAST, *[reply(None, page_call(i, 1 + i % 3, limit=1)) for i in range(10)]
        )
        pro, _ = make_agent(
            ModelRole.PRO,
            reply(None, ToolCall("w", "write_file", {"file_path": "out.txt", "content": "done"})),
            reply("已完成"),
        )
        leader = self.make_leader(fast, pro, interactive=False)
        leader.tasks = {
            "reader": SubTask("reader", "读", ModelRole.FAST, target_files=["ai.js"]),
            "writer": SubTask("writer", "写", ModelRole.PRO, target_files=["out.txt"]),
        }
        real_tool = leader._run_workspace_tool
        entered, written = asyncio.Event(), asyncio.Event()

        async def interleave(tc, role, *args, **kwargs):
            if tc.id == "page-3":
                entered.set()
                await written.wait()
            if tc.id == "w":
                await entered.wait()
            result = await real_tool(tc, role, *args, **kwargs)
            if tc.id == "w":
                written.set()
            return result

        with patch.object(leader, "_run_workspace_tool", new=interleave):
            await asyncio.wait_for(asyncio.gather(*(
                leader._execute_worker_task(task_id, enforce_target_files=True)
                for task_id in leader.tasks
            )), timeout=10)
        self.assertEqual(leader.tasks["writer"].status, "completed")
        self.assertEqual((self.root / "out.txt").read_text(encoding="utf-8"), "done")
        self.assertEqual(stream.await_count, 7)
        self.assertIn("3 步循环", leader.tasks["reader"].history[-1].error)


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

    async def test_single_model_keeps_seventh_result_and_paging_footer_with_room(self):
        make_paged_file(self.root)
        session = ChatSession(Config(), str(self.root), interactive=False)
        self.addAsyncCleanup(session.aclose)
        session.config.role_configs["fast"].context_window = 256_000
        responses = [reply(None, page_call(i, 1 + i * 78)) for i in range(7)]
        fast, stream = make_agent(ModelRole.FAST, *responses, reply("完成"))
        session.coordinator.agents = {ModelRole.FAST: fast}
        await session.process_message("读取前七页")
        self.assertEqual(stream.await_count, 8)
        sent = stream.await_args.kwargs["messages"]
        first = next(m for m in sent if m.tool_call_id == "page-0")
        self.assertIn("下一页: offset=79", first.content)
        self.assertGreater(len(first.content), 7800)
        self.assertEqual(first.content, next(m.content for m in session.messages if m.tool_call_id == "page-0"))

    async def test_single_auto_and_plan_use_actual_pages_when_limits_vary(self):
        make_paged_file(self.root)
        for mode in ("fast", "auto", "plan"):
            with self.subTest(mode=mode):
                session = ChatSession(Config(), str(self.root), interactive=False)
                self.addAsyncCleanup(session.aclose)
                responses = [reply(None, page_call(i, 1, 500 + i)) for i in range(5)]
                fast, stream = make_agent(ModelRole.FAST, *responses, reply("未拦截"))
                session.coordinator.agents = {ModelRole.FAST: fast}
                if mode == "plan":
                    await session.generate_plan("调研")
                elif mode == "auto":
                    await session.coordinator._quick_response("读取", interactive=False)
                else:
                    await session.process_message("读取")
                self.assertEqual(stream.await_count, 4)
                error = session.coordinator.last_error if mode == "auto" else session.last_error
                self.assertIn("循环", error)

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
