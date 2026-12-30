"""Offline regression tests for the tiered Leader-Worker architecture."""

import asyncio
import os
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import create_autospec, patch

from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.codebase import WorkHistory
from hydra_code.config import parse_config
from hydra_code.memory import ConversationMemory
from hydra_code.orchestration.coordinator import DynamicCoordinator, ModelAgent
from hydra_code.orchestration.leader import (
    LEADER_CONTEXT_GUARD_CHARS,
    MAX_TOTAL_REVISIONS,
    LeaderCollaborator,
)
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import ToolRegistry, get_default_tools


def reply(content=None, *calls):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls))


def write_call(call_id, name, content="ok"):
    return ToolCall(call_id, "write_file", {"file_path": name, "content": content})


def make_agent(role, *responses, model_name=None, description=""):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = responses
    agent = ModelAgent(
        role=role,
        model_name=model_name or role.value,
        client=client,
        description=description,
    )
    return agent, client.chat_stream


class LeaderArchitectureTests(IsolatedAsyncioTestCase):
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

    def make_leader(self, *agents, work_history=None, memory=None, leader_role=ModelRole.OPUS):
        return LeaderCollaborator(
            {agent.role: agent for agent in agents},
            self.registry,
            str(self.root),
            leader_role=leader_role,
            work_history=work_history,
            memory=memory,
        )

    async def test_permissions_lock_writes_until_take_over_and_open_without_workers(self):
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(None, write_call("w1", "blocked.txt", "no")),
            reply(None, ToolCall("t1", "take_over", {"reason": "small fix"})),
            reply(None, write_call("w2", "allowed.txt", "yes")),
            reply(None, ToolCall("f1", "finish_task", {"summary": "done"})),
        )
        fast, _ = make_agent(ModelRole.FAST)
        result = await self.make_leader(opus, fast).execute("edit")

        self.assertEqual(result, "done")
        self.assertFalse((self.root / "blocked.txt").exists())
        self.assertEqual((self.root / "allowed.txt").read_text(encoding="utf-8"), "yes")

        round1_tools = {t.name for t in opus_stream.await_args_list[0].kwargs["tools"]}
        self.assertIn("read_file", round1_tools)
        self.assertIn("delegate_task", round1_tools)
        self.assertIn("take_over", round1_tools)
        self.assertIn("finish_task", round1_tools)
        self.assertNotIn("write_file", round1_tools)
        self.assertNotIn("run_command", round1_tools)

        round2_msgs = opus_stream.await_args_list[1].kwargs["messages"]
        blocked_reply = [m for m in round2_msgs if m.role == Role.TOOL and m.tool_call_id == "w1"]
        self.assertIn("未解锁", blocked_reply[0].content)

        round3_tools = {t.name for t in opus_stream.await_args_list[2].kwargs["tools"]}
        self.assertIn("write_file", round3_tools)
        self.assertIn("run_command", round3_tools)
        self.assertNotIn("take_over", round3_tools)

        solo, solo_stream = make_agent(
            ModelRole.OPUS,
            reply(None, ToolCall("f", "finish_task", {"summary": "solo"})),
        )
        self.assertEqual(await self.make_leader(solo).execute("solo"), "solo")
        solo_tools = {t.name for t in solo_stream.await_args.kwargs["tools"]}
        self.assertIn("write_file", solo_tools)
        self.assertNotIn("take_over", solo_tools)
        self.assertNotIn("delegate_task", solo_tools)

    async def test_disjoint_delegations_run_in_parallel_and_conflicting_run_serially(self):
        both_entered = asyncio.Event()
        active = 0

        async def parallel_worker(**kwargs):
            nonlocal active
            active += 1
            if active == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=2)
            return reply("worker finished")

        d1 = ToolCall("d1", "delegate_task", {
            "worker_role": "fast", "task_description": "a", "target_files": ["src/a.py"],
        })
        d2 = ToolCall("d2", "delegate_task", {
            "worker_role": "pro", "task_description": "b", "target_files": ["src/b.py"],
        })
        opus_snapshots = []

        async def scripted_opus(**kwargs):
            opus_snapshots.append(list(kwargs["messages"]))
            return [
                reply(None, d1, d2),
                reply(None, ToolCall("f", "finish_task", {"summary": "parallel ok"})),
            ][len(opus_snapshots) - 1]

        opus, opus_stream = make_agent(ModelRole.OPUS)
        opus_stream.side_effect = scripted_opus
        fast, fast_stream = make_agent(ModelRole.FAST)
        pro, pro_stream = make_agent(ModelRole.PRO)
        fast_stream.side_effect = parallel_worker
        pro_stream.side_effect = parallel_worker

        result = await self.make_leader(opus, fast, pro).execute("two files")
        self.assertEqual(result, "parallel ok")
        round2_tools = [m.tool_call_id for m in opus_snapshots[1] if m.role == Role.TOOL]
        self.assertEqual(round2_tools, ["d1", "d2"])

        # Conflicting (parent/child) and missing target_files must serialize.
        cases = [
            (["src"], ["src/a.py"]),
            ([], ["src/b.py"]),
        ]
        for files_a, files_b in cases:
            with self.subTest(files_a=files_a, files_b=files_b):
                events = []

                def make_serial(label):
                    async def run(**kwargs):
                        events.append(f"start-{label}")
                        await asyncio.sleep(0)
                        events.append(f"end-{label}")
                        return reply("ok")
                    return run

                c1 = ToolCall("c1", "delegate_task", {
                    "worker_role": "fast", "task_description": "a", "target_files": files_a,
                })
                c2 = ToolCall("c2", "delegate_task", {
                    "worker_role": "pro", "task_description": "b", "target_files": files_b,
                })
                leader, _ = make_agent(
                    ModelRole.OPUS,
                    reply(None, c1, c2),
                    reply(None, ToolCall("f", "finish_task", {"summary": "serial ok"})),
                )
                w1, w1_s = make_agent(ModelRole.FAST)
                w2, w2_s = make_agent(ModelRole.PRO)
                w1_s.side_effect = make_serial("a")
                w2_s.side_effect = make_serial("b")
                await self.make_leader(leader, w1, w2).execute("serial")
                self.assertEqual(events, ["start-a", "end-a", "start-b", "end-b"])

    async def test_objective_ledger_shared_changes_and_session_history_sync(self):
        history = WorkHistory()
        memory = ConversationMemory()
        d1 = ToolCall("d1", "delegate_task", {
            "worker_role": "fast", "task_description": "create a.txt", "target_files": ["a.txt"],
        })
        d2 = ToolCall("d2", "delegate_task", {
            "worker_role": "pro", "task_description": "verify", "target_files": ["b.txt"],
        })
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(None, d1),
            reply(None, d2),
            reply(None, ToolCall("f", "finish_task", {"summary": "checked"})),
        )
        fast, _ = make_agent(
            ModelRole.FAST,
            reply(None, write_call("w", "a.txt", "hello")),
            reply("created a.txt"),
        )
        pro, pro_stream = make_agent(
            ModelRole.PRO,
            reply("我已经修改了所有文件并测试通过"),  # dishonest claim with zero tool calls
        )
        await self.make_leader(opus, fast, pro, work_history=history, memory=memory).execute("sync")

        self.assertEqual(history.files_created, ["a.txt"])
        self.assertEqual(memory.files_created, ["a.txt"])

        round2_msgs = opus_stream.await_args_list[1].kwargs["messages"]
        d1_res = [m for m in round2_msgs if m.role == Role.TOOL and m.tool_call_id == "d1"][0].content
        self.assertIn("[客观执行账单]", d1_res)
        self.assertIn("a.txt", d1_res)

        pro_user = pro_stream.await_args.kwargs["messages"][1].content
        self.assertIn("a.txt", pro_user)

        round3_msgs = opus_stream.await_args_list[2].kwargs["messages"]
        d2_res = [m for m in round3_msgs if m.role == Role.TOOL and m.tool_call_id == "d2"][0].content
        self.assertIn("无（未执行写操作）", d2_res)

    async def test_review_loop_reuses_context_warns_stagnation_escalates_and_caps(self):
        delegate = ToolCall("d1", "delegate_task", {
            "worker_role": "fast", "task_description": "fix bug", "target_files": ["bug.py"],
        })
        reject_same = ToolCall("r1", "review_task", {
            "task_id": "task_1", "approved": False, "feedback": "still broken",
        })
        escalate = ToolCall("r2", "review_task", {
            "task_id": "task_1", "approved": False, "feedback": "take over", "escalate_to": "pro",
        })
        reject_again = ToolCall("r3", "review_task", {
            "task_id": "task_1", "approved": False, "feedback": "one more",
        })
        reject_over = ToolCall("r4", "review_task", {
            "task_id": "task_1", "approved": False, "feedback": "too many",
        })
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(None, delegate),
            reply(None, reject_same),
            reply(None, escalate),
            reply(None, reject_again),
            reply(None, reject_over),
            reply(None, ToolCall("f", "finish_task", {"summary": "done"})),
        )
        fast_snapshots = []
        fast_replies = [
            reply(None, ToolCall("bad", "read_file", {"file_path": "missing.py"})),
            reply("attempt 1"),
            reply(None, ToolCall("bad2", "read_file", {"file_path": "missing.py"})),
            reply("attempt 2"),
        ]

        async def scripted_fast(**kwargs):
            fast_snapshots.append(list(kwargs["messages"]))
            return fast_replies[len(fast_snapshots) - 1]

        fast, fast_stream = make_agent(ModelRole.FAST)
        fast_stream.side_effect = scripted_fast
        pro, pro_stream = make_agent(
            ModelRole.PRO,
            reply(None, write_call("p1", "bug.py", "fixed")),
            reply("pro fixed"),
            reply("pro polished"),
        )
        collaborator = self.make_leader(opus, fast, pro)
        await collaborator.execute("bug")

        # Revision 1 reused fast's existing messages.
        fast_rev_msgs = fast_snapshots[2]
        self.assertTrue(any(m.role == Role.TOOL and m.tool_call_id == "bad" for m in fast_rev_msgs))
        self.assertTrue(any(m.role == Role.USER and "still broken" in m.content for m in fast_rev_msgs))

        # Stagnation warning triggered because revision 1 had no writes and a failed tool call.
        after_r1 = [
            m for m in opus_stream.await_args_list[2].kwargs["messages"]
            if m.role == Role.TOOL and m.tool_call_id == "r1"
        ][0].content
        self.assertIn("[无进展预警]", after_r1)

        # Escalation switched to pro with previous ledger and feedback in USER message.
        pro_msgs = pro_stream.await_args_list[0].kwargs["messages"]
        self.assertEqual(pro_msgs[0].role, Role.SYSTEM)
        self.assertEqual(pro_msgs[1].role, Role.USER)
        pro_user = pro_msgs[1].content
        self.assertIn("前序尝试执行账单", pro_user)
        self.assertIn("take over", pro_user)

        # Hard cap reached at MAX_TOTAL_REVISIONS (3).
        after_r4 = [
            m for m in opus_stream.await_args_list[5].kwargs["messages"]
            if m.role == Role.TOOL and m.tool_call_id == "r4"
        ][0].content
        self.assertIn(f"最大返工次数 ({MAX_TOTAL_REVISIONS})", after_r4)
        self.assertEqual(pro_stream.await_count, 3)

        # Approval clears stored worker messages to free memory.
        opus2, _ = make_agent(
            ModelRole.OPUS,
            reply(None, ToolCall("d", "delegate_task", {"worker_role": "fast", "task_description": "x"})),
            reply(None, ToolCall("ok", "review_task", {"task_id": "task_1", "approved": True})),
            reply(None, ToolCall("f", "finish_task", {"summary": "approved"})),
        )
        fast2, _ = make_agent(ModelRole.FAST, reply("done"))
        c2 = self.make_leader(opus2, fast2)
        await c2.execute("approve")
        self.assertEqual(c2.tasks["task_1"].status, "reviewed")
        self.assertEqual(c2.tasks["task_1"].messages, [])

    async def test_plan_text_mentioning_completion_does_not_end_early(self):
        opus, stream = make_agent(
            ModelRole.OPUS,
            reply("计划：\n1. 查看代码\n2. 等全部任务完成后我会汇总结果。"),
            reply(None, ToolCall("f", "finish_task", {"summary": "final summary"})),
        )
        result = await self.make_leader(opus).execute("plan")
        self.assertEqual(result, "final summary")
        self.assertEqual(stream.await_count, 2)

    async def test_four_core_roles_ignore_legacy_chat_and_cache_friendly_guard(self):
        config = parse_config({
            "models": {
                "m-fast": {
                    "api_key_ref": "env:HYDRA_TEST_KEY",
                    "base_url": "https://test.invalid",
                    "model_name": "fast-model",
                    "description": "fast desc",
                },
                "m-opus": {
                    "api_key_ref": "env:HYDRA_TEST_KEY",
                    "base_url": "https://test.invalid",
                    "model_name": "opus-model",
                },
            },
            "roles": {"chat": "m-fast", "fast": "m-fast", "opus": "m-opus"},
        })
        with (
            patch.object(os, "environ", os.environ | {"HYDRA_TEST_KEY": "test-key"}),
            patch("hydra_code.orchestration.coordinator.create_client"),
        ):
            coordinator = DynamicCoordinator(config, str(self.root))
        self.assertEqual(set(coordinator.agents.keys()), {ModelRole.FAST, ModelRole.OPUS})

        leader = LeaderCollaborator(coordinator.agents, self.registry, str(self.root))
        self.assertEqual(set(leader.workers.keys()), {ModelRole.FAST})
        profile = leader._format_workers_profile()
        self.assertIn("fast-model", profile)
        self.assertIn("fast desc", profile)
        self.assertIn("轻量经济档", profile)

        opus, stream = make_agent(
            ModelRole.OPUS,
            reply(None, ToolCall("f", "finish_task", {"summary": "ok"})),
        )
        await self.make_leader(opus).execute("fix a bug")
        sys_prompt = stream.await_args.kwargs["messages"][0].content
        self.assertNotIn("用户意图是【新建】", sys_prompt)

        # Under guard threshold, messages list is returned untouched (same object).
        short_msgs = [Message(Role.SYSTEM, "sys"), Message(Role.USER, "hi")]
        self.assertIs(leader._prepare_leader_messages(short_msgs), short_msgs)

        # Over guard threshold, only older oversized TOOL outputs are trimmed; pairs stay intact.
        huge = "x" * (LEADER_CONTEXT_GUARD_CHARS + 5000)
        long_msgs = [
            Message(Role.SYSTEM, "sys"),
            Message(Role.USER, "req"),
            Message(Role.ASSISTANT, "call", reasoning_content="secret", tool_calls=[ToolCall("c1", "read_file", {})]),
            Message(Role.TOOL, huge, tool_call_id="c1"),
        ] + [Message(Role.USER, f"u{i}") for i in range(6)]
        guarded = leader._prepare_leader_messages(long_msgs)
        self.assertIsNot(guarded, long_msgs)
        self.assertIsNone(guarded[2].reasoning_content)
        self.assertEqual(guarded[3].tool_call_id, "c1")
        self.assertIn("已为控制上下文长度而截断", guarded[3].content)
        self.assertEqual(len(guarded), len(long_msgs))

    async def test_leader_worker_system_prefix_is_stable_across_tasks(self):
        d1 = ToolCall("t1", "delegate_task", {
            "worker_role": "fast",
            "task_description": "first task alpha",
            "target_files": ["a.py"],
        })
        d2 = ToolCall("t2", "delegate_task", {
            "worker_role": "fast",
            "task_description": "second task beta",
            "target_files": ["b.py"],
        })
        opus, _ = make_agent(
            ModelRole.OPUS,
            reply(None, d1),
            reply(None, d2),
            reply(None, ToolCall("fin", "finish_task", {"summary": "done"})),
        )
        fast, fast_stream = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("wa", "write_file", {"file_path": "a.py", "content": "a"})),
            reply("alpha done"),
            reply(None, ToolCall("wb", "write_file", {"file_path": "b.py", "content": "b"})),
            reply("beta done"),
        )
        leader = self.make_leader(opus, fast)
        await leader.execute("build two modules", context="SHARED_REPO_CONTEXT")

        first_msgs = fast_stream.await_args_list[0].kwargs["messages"]
        second_msgs = fast_stream.await_args_list[2].kwargs["messages"]
        self.assertEqual(first_msgs[0].role, Role.SYSTEM)
        self.assertEqual(second_msgs[0].role, Role.SYSTEM)
        self.assertEqual(first_msgs[0].content, second_msgs[0].content)
        self.assertIn("SHARED_REPO_CONTEXT", first_msgs[0].content)
        self.assertNotIn("first task alpha", first_msgs[0].content)
        self.assertNotIn("second task beta", second_msgs[0].content)
        self.assertIn("first task alpha", first_msgs[1].content)
        self.assertIn("second task beta", second_msgs[1].content)
        self.assertIn("完成 task_1", second_msgs[1].content)

    async def test_active_turn_reasoning_content_preserved_and_worker_error_visible(self):
        from hydra_code.orchestration.utils import guard_messages_for_window
        from hydra_code.tools.command_tools import CheckCommandTool
        from hydra_code.ui import LeaderMonitor, ui

        huge = "x" * (LEADER_CONTEXT_GUARD_CHARS + 2000)
        opus_dummy, _ = make_agent(ModelRole.OPUS, reply("ok"))
        leader = self.make_leader(opus_dummy)
        active_msgs = [
            Message(Role.SYSTEM, "sys"),
            Message(Role.USER, "single task"),
            Message(Role.ASSISTANT, "", reasoning_content="think-1", tool_calls=[ToolCall("c1", "read_file", {})]),
            Message(Role.TOOL, huge, tool_call_id="c1"),
            Message(Role.ASSISTANT, "", reasoning_content="think-2", tool_calls=[ToolCall("c2", "read_file", {}), ToolCall("c3", "read_file", {})]),
            Message(Role.TOOL, "r2", tool_call_id="c2"),
            Message(Role.TOOL, "r3", tool_call_id="c3"),
            Message(Role.ASSISTANT, "", reasoning_content="think-3", tool_calls=[ToolCall("c4", "read_file", {})]),
            Message(Role.TOOL, "r4", tool_call_id="c4"),
            Message(Role.ASSISTANT, "", reasoning_content="think-4", tool_calls=[ToolCall("c5", "read_file", {})]),
            Message(Role.TOOL, "r5", tool_call_id="c5"),
        ]
        prepared = leader._prepare_leader_messages(active_msgs)
        self.assertEqual(prepared[2].reasoning_content, "think-1")
        self.assertEqual(prepared[4].reasoning_content, "think-2")
        self.assertIn("已为控制上下文长度而截断", prepared[3].content)

        # 多工具并发导致 assistant 位于倒数第 3 位时，窗口裁剪也应保留其 reasoning_content
        window_msgs = [
            Message(Role.SYSTEM, "sys"),
            Message(Role.USER, "task"),
            Message(Role.ASSISTANT, "", reasoning_content="active-rc", tool_calls=[ToolCall("a1", "read_file", {}), ToolCall("a2", "read_file", {})]),
            Message(Role.TOOL, "y" * 16000, tool_call_id="a1"),
            Message(Role.TOOL, "z" * 16000, tool_call_id="a2"),
        ]
        guarded = guard_messages_for_window(window_msgs, context_window=8192, task_index=1)
        kept_assistant = next(m for m in guarded if m.role == Role.ASSISTANT)
        self.assertEqual(kept_assistant.reasoning_content, "active-rc")

        # 串行与并行 Worker 异常均不得被 detail="" 覆盖
        d_serial = ToolCall("ds", "delegate_task", {"worker_role": "pro", "task_description": "serial fail"})
        d_p1 = ToolCall("p1", "delegate_task", {"worker_role": "fast", "task_description": "p1", "target_files": ["a.py"]})
        d_p2 = ToolCall("p2", "delegate_task", {"worker_role": "pro", "task_description": "p2", "target_files": ["b.py"]})
        opus, _ = make_agent(
            ModelRole.OPUS,
            reply(None, d_serial),
            reply(None, d_p1, d_p2),
            reply(None, ToolCall("fin", "finish_task", {"summary": "done"})),
        )
        fast, _ = make_agent(ModelRole.FAST, RuntimeError("fast 400 invalid thinking"))
        pro, _ = make_agent(
            ModelRole.PRO,
            RuntimeError("pro timeout 120s"),
            RuntimeError("pro stream reset"),
        )
        monitor = LeaderMonitor()
        all_logs: list[str] = []
        orig_add_log = monitor.add_log

        def spy_add_log(msg):
            all_logs.append(msg)
            orig_add_log(msg)

        monitor.add_log = spy_add_log
        with patch.object(ui, "create_leader_monitor", return_value=monitor):
            await self.make_leader(opus, fast, pro).execute("run tasks")
        self.assertIn("pro timeout 120s", monitor.tasks["task_1"]["detail"])
        self.assertIn("fast 400 invalid thinking", monitor.tasks["task_2"]["detail"])
        self.assertIn("pro stream reset", monitor.tasks["task_3"]["detail"])
        self.assertTrue(any("pro timeout 120s" in line for line in all_logs))
        self.assertTrue(any("fast 400 invalid thinking" in line for line in all_logs))
        self.assertTrue(any("pro stream reset" in line for line in all_logs))

        self.assertEqual(CheckCommandTool().get_definition().parameters.get("required"), [])
