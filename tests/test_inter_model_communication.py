"""Offline regression tests for hardened inter-model communication in Parallel and Leader modes."""

import asyncio
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import create_autospec

from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.leader import WORKER_REPORT_LIMIT, LeaderCollaborator
from hydra_code.orchestration.parallel import (
    MAX_HELP_CALLS_PER_MODULE,
    ArchitecturePlan,
    ModuleSpec,
    ParallelCollaborator,
    ParallelTask,
)
from hydra_code.orchestration.roles import ModelRole
from hydra_code.orchestration.state import CollaborationState
from hydra_code.orchestration.utils import clip_head_tail, is_within_target_files
from hydra_code.tools import ToolRegistry, get_default_tools


def reply(content=None, *calls):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls))


def make_agent(role, *responses):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = list(responses)
    return ModelAgent(role, role.value, client), client.chat_stream


class StateAndUtilsTests(TestCase):
    def test_owner_id_isolation_atomic_acquire_all_and_safe_discoveries(self):
        state = CollaborationState("req")
        self.assertTrue(state.acquire("shared.py", "module_0:a"))
        # 同角色不同模块传入不同 owner_id，不会穿透且不能误释放他人锁
        self.assertFalse(state.acquire("shared.py", "module_1:b"))
        state.release("shared.py", "module_1:b")
        self.assertFalse(state.acquire("shared.py", "module_1:b"))

        # acquire_all 遇到部分冲突时不得占用空闲锁
        self.assertFalse(state.acquire_all(["free.py", "shared.py"], "module_2:c"))
        self.assertTrue(state.acquire("free.py", "module_3:d"))
        state.release_all(["shared.py"], "module_0:a")
        state.release_all(["free.py"], "module_3:d")

        state.add_discovery("a (fast)", "interface", "返回 list[str] 与 dict[str, int]")
        self.assertEqual(state.discovery_count(), 1)
        state.add_discovery("b (pro)", "warning", "注意 config[0] 可能为空")
        inc = state.get_discoveries(since=1)
        self.assertEqual(len(inc), 1)
        self.assertIn("config[0]", inc[0].content)
        state.record_change("[fast] 创建 a.py")
        ctx = state.get_relevant_context()
        self.assertIn("list[str]", ctx)
        self.assertIn("创建 a.py", ctx)

    def test_clip_head_tail_and_target_file_bounds(self):
        raw = "HEAD_START " + ("x" * 200) + " TAIL_CONCLUSION"
        clipped = clip_head_tail(raw, 80)
        self.assertLessEqual(len(clipped), 80)
        self.assertIn("HEAD_START", clipped)
        self.assertIn("TAIL_CONCLUSION", clipped)

        self.assertTrue(is_within_target_files("src/a.py", ["src"]))
        self.assertTrue(is_within_target_files("./src/a.py", ["src/a.py"]))
        self.assertFalse(is_within_target_files("src", ["src/a.py"]))
        self.assertFalse(is_within_target_files("pyproject.toml", ["src/a.py"]))


class ParallelCommunicationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        capture = redirect_stdout(StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        self.registry = ToolRegistry(auto_approve=True)
        for tool in get_default_tools():
            self.registry.register(tool)

    async def test_share_discovery_brackets_incremental_sync_and_downstream_forwarding(self):
        plan = {
            "modules": [
                {"name": "m1", "role": "fast", "target_files": ["m1.py"]},
                {"name": "m2", "role": "pro", "target_files": ["m2.py"]},
            ],
            "execution_order": [["m1"], ["m2"]],
        }
        fast, _ = make_agent(
            ModelRole.FAST,
            reply(None,
                  ToolCall("d1", "share_discovery", {"kind": "interface", "summary": "get_items() -> list[str]"}),
                  ToolCall("d2", "share_discovery", {"kind": "warning", "summary": "data[0] 不可为空"})),
            reply("m1 finished"),
        )
        pro, pro_stream = make_agent(ModelRole.PRO, RuntimeError("trigger repair"))
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("repair analysis"),
            reply("repaired"),
            reply("final integrated report"),
        )

        collab = ParallelCollaborator(
            {ModelRole.FAST: fast, ModelRole.PRO: pro, ModelRole.OPUS: opus},
            self.registry, str(self.root),
        )
        res = await collab.execute("build app")
        self.assertEqual(res, "final integrated report")
        self.assertEqual(collab.state.discovery_count(), 2)
        m2_prompt = pro_stream.await_args_list[0].kwargs["messages"][1].content
        self.assertIn("list[str]", m2_prompt)
        self.assertIn("data[0]", m2_prompt)
        repair_prompt = opus_stream.await_args_list[1].kwargs["messages"][1].content
        self.assertIn("list[str]", repair_prompt)
        integrate_prompt = opus_stream.await_args_list[3].kwargs["messages"][1].content
        self.assertIn("data[0]", integrate_prompt)

    async def test_request_help_preloads_files_offers_readonly_tools_and_caps_calls(self):
        (self.root / "helper_ctx.py").write_text("ANSWER_TOKEN = 42\n", encoding="utf-8")
        plan = {"modules": [{"name": "m1", "role": "fast", "target_files": ["m1.py"]}]}
        help_calls = [
            ToolCall(f"h{i}", "request_help", {
                "target_role": "opus",
                "question": f"第 {i} 次求助",
                "relevant_files": ["helper_ctx.py"],
            })
            for i in range(MAX_HELP_CALLS_PER_MODULE + 1)
        ]
        fast, fast_stream = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("self_h", "request_help", {"target_role": "fast", "question": "self"})),
            reply(None, *help_calls),
            reply("fast done with help"),
        )
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            # Helper 第 1 次求助：先调用 read_file 验证只读工具可用
            reply(None, ToolCall("hr1", "read_file", {"file_path": "helper_ctx.py"})),
            reply("建议返回 ANSWER_TOKEN"),
            # Helper 第 2 次求助
            reply("二次建议"),
            reply("integrated"),
        )
        collab = ParallelCollaborator(
            {ModelRole.FAST: fast, ModelRole.OPUS: opus}, self.registry, str(self.root)
        )
        await collab.execute("help test")

        # 自问被拒绝，前 2 次求助成功，第 3 次被上限拦截
        round2_msgs = [m.content for m in fast_stream.await_args_list[1].kwargs["messages"] if m.role == Role.TOOL]
        self.assertTrue(any("不能向自己的角色" in c for c in round2_msgs))
        round3_msgs = [m.content for m in fast_stream.await_args_list[2].kwargs["messages"] if m.role == Role.TOOL]
        self.assertTrue(any("ANSWER_TOKEN" in c for c in round3_msgs))
        self.assertTrue(any("求助上限" in c for c in round3_msgs))

        # Helper 收到了预读文件内容且仅拥有只读工具
        helper_call_kwargs = opus_stream.await_args_list[1].kwargs
        self.assertIn("ANSWER_TOKEN = 42", helper_call_kwargs["messages"][1].content)
        helper_tools = {t.name for t in helper_call_kwargs["tools"]}
        self.assertIn("read_file", helper_tools)
        self.assertNotIn("write_file", helper_tools)

    async def test_parallel_batch_enforces_target_files_and_same_role_lock_isolation(self):
        plan = {
            "modules": [
                {"name": "m1", "role": "fast", "target_files": ["m1.py"]},
                {"name": "m2", "role": "fast", "target_files": ["m2.py"]},
            ],
            "execution_order": [["m1", "m2"]],
        }
        both = asyncio.Event()
        seen = 0

        async def parallel_fast(**kwargs):
            nonlocal seen
            prompt = kwargs["messages"][1].content
            seen += 1
            if seen <= 2:
                if seen == 2:
                    both.set()
                await asyncio.wait_for(both.wait(), timeout=2)
                if "m1" in prompt.splitlines()[0] or "模块名: m1" in prompt:
                    return reply(None, ToolCall("bad_w", "write_file", {"file_path": "m2.py", "content": "x"}))
                return reply(None, ToolCall("ok_w", "write_file", {"file_path": "m2.py", "content": "ok"}))
            return reply("done")

        fast, fast_stream = make_agent(ModelRole.FAST)
        fast_stream.side_effect = parallel_fast
        sonnet, _ = make_agent(ModelRole.SONNET, reply(json.dumps(plan)), reply("sonnet integrated"))
        collab = ParallelCollaborator(
            {ModelRole.FAST: fast, ModelRole.SONNET: sonnet}, self.registry, str(self.root)
        )
        res = await collab.execute("two same-role modules")
        self.assertEqual(res, "sonnet integrated")
        self.assertEqual((self.root / "m2.py").read_text(encoding="utf-8"), "ok")
        # 确认 m1 的越界写被并发写保护拦截
        all_sent = [
            m.content for call in fast_stream.await_args_list
            for m in call.kwargs["messages"] if m.role == Role.TOOL
        ]
        self.assertTrue(any("并发写保护" in c for c in all_sent))

    async def test_parallel_worker_loop_detector_stops_repeated_calls(self):
        plan = {"modules": [{"name": "m1", "role": "fast", "target_files": ["m1.py"]}]}
        same = ToolCall("s", "list_directory", {"path": "."})
        fast, fast_stream = make_agent(
            ModelRole.FAST,
            reply(None, same), reply(None, same), reply(None, same), reply(None, same),
        )
        opus, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("analysis"),
            reply("repaired"),
            reply("integrated"),
        )
        collab = ParallelCollaborator(
            {ModelRole.FAST: fast, ModelRole.OPUS: opus}, self.registry, str(self.root)
        )
        await collab.execute("loop")
        self.assertEqual(fast_stream.await_count, 4)


class LeaderCommunicationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        capture = redirect_stdout(StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        self.registry = ToolRegistry(auto_approve=True)
        for tool in get_default_tools():
            self.registry.register(tool)

    async def test_leader_ledger_error_tail_head_tail_report_and_escalation_handoff(self):
        tail_marker = "FINAL_TEST_SUMMARY_987"
        long_report = "INTRO_OVERVIEW\n" + ("detail " * (WORKER_REPORT_LIMIT // 5)) + "\n" + tail_marker
        d1 = ToolCall("d1", "delegate_task", {
            "worker_role": "fast", "task_description": "fix", "target_files": ["a.py"],
        })
        esc = ToolCall("r1", "review_task", {
            "task_id": "task_1", "approved": False, "feedback": "请继续修复", "escalate_to": "pro",
        })
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(None, d1),
            reply(None, esc),
            reply(None, ToolCall("f", "finish_task", {"summary": "ok"})),
        )
        fast, _ = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("bad", "read_file", {"file_path": "no_such_file.py"})),
            reply(long_report),
        )
        pro, pro_stream = make_agent(ModelRole.PRO, reply("pro solved"))

        leader = LeaderCollaborator(
            {ModelRole.OPUS: opus, ModelRole.FAST: fast, ModelRole.PRO: pro},
            self.registry, str(self.root), interactive=False,
        )
        res = await leader.execute("investigate")
        self.assertEqual(res, "ok")

        # 账单含最近失败摘要，且汇报采用头尾截断保留末尾结论
        d1_ret = [
            m.content for m in opus_stream.await_args_list[1].kwargs["messages"]
            if m.role == Role.TOOL and m.tool_call_id == "d1"
        ][0]
        self.assertIn("最近失败摘要:", d1_ret)
        self.assertIn("INTRO_OVERVIEW", d1_ret)
        self.assertIn(tail_marker, d1_ret)

        # escalate_to 移交时携带前序 Worker 排查汇报（置于 USER 消息以保护 SYSTEM 前缀缓存）
        pro_msgs = pro_stream.await_args.kwargs["messages"]
        self.assertEqual(pro_msgs[0].role, Role.SYSTEM)
        self.assertEqual(pro_msgs[1].role, Role.USER)
        pro_user = pro_msgs[1].content
        self.assertIn("前序 Worker 排查汇报", pro_user)
        self.assertIn(tail_marker, pro_user)

        # _shared_changes 记录完成摘要
        self.assertTrue(any("完成 task_1" in item for item in leader._shared_changes))

    async def test_leader_parallel_delegation_blocks_out_of_scope_writes_but_serial_allows(self):
        both = asyncio.Event()
        active = 0

        d1 = ToolCall("d1", "delegate_task", {
            "worker_role": "fast", "task_description": "a", "target_files": ["a.py"],
        })
        d2 = ToolCall("d2", "delegate_task", {
            "worker_role": "pro", "task_description": "b", "target_files": ["b.py"],
        })
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(None, d1, d2),
            reply(None, ToolCall("f", "finish_task", {"summary": "done"})),
        )
        fast, fast_stream = make_agent(ModelRole.FAST)
        pro, pro_stream = make_agent(ModelRole.PRO)
        f_calls = 0

        async def f_run(**kwargs):
            nonlocal f_calls, active
            f_calls += 1
            if f_calls == 1:
                active += 1
                if active == 2:
                    both.set()
                await asyncio.wait_for(both.wait(), timeout=2)
                return reply(None, ToolCall("bw1", "write_file", {"file_path": "other.py", "content": "bad"}))
            return reply("fast done")

        p_calls = 0

        async def p_run(**kwargs):
            nonlocal p_calls, active
            p_calls += 1
            if p_calls == 1:
                active += 1
                if active == 2:
                    both.set()
                await asyncio.wait_for(both.wait(), timeout=2)
                return reply(None, ToolCall("okb", "write_file", {"file_path": "b.py", "content": "good"}))
            return reply("pro done")

        fast_stream.side_effect = f_run
        pro_stream.side_effect = p_run

        leader = LeaderCollaborator(
            {ModelRole.OPUS: opus, ModelRole.FAST: fast, ModelRole.PRO: pro},
            self.registry, str(self.root), interactive=False,
        )
        await leader.execute("concurrent guard")
        self.assertFalse((self.root / "other.py").exists())
        self.assertEqual((self.root / "b.py").read_text(encoding="utf-8"), "good")
        self.assertTrue(any("并发写保护" in m.content for m in fast_stream.await_args_list[1].kwargs["messages"] if m.role == Role.TOOL))

        # 串行委派不强制拦截越界写入
        opus_s, _ = make_agent(
            ModelRole.OPUS,
            reply(None, d1),
            reply(None, ToolCall("f2", "finish_task", {"summary": "serial"})),
        )
        fast_s, _ = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("sw", "write_file", {"file_path": "other.py", "content": "allowed"})),
            reply("serial done"),
        )
        leader_s = LeaderCollaborator(
            {ModelRole.OPUS: opus_s, ModelRole.FAST: fast_s},
            self.registry, str(self.root), interactive=False,
        )
        await leader_s.execute("serial flexible")
        self.assertEqual((self.root / "other.py").read_text(encoding="utf-8"), "allowed")

    async def test_parallel_worker_system_prefix_is_stable_across_modules(self):
        fast, fast_stream = make_agent(
            ModelRole.FAST,
            reply("mod_a done"),
            reply("mod_b done"),
        )
        collab = ParallelCollaborator(
            {ModelRole.FAST: fast},
            self.registry,
            str(self.root),
            domain="coding",
            interactive=False,
        )
        mod_a = ModuleSpec("mod_a", "implement alpha", "def a()", ModelRole.FAST, target_files=["a.py"])
        mod_b = ModuleSpec("mod_b", "implement beta", "def b()", ModelRole.FAST, target_files=["b.py"])
        collab.architecture = ArchitecturePlan(
            modules=[mod_a, mod_b],
            interfaces={"mod_a": "def a()", "mod_b": "def b()"},
            execution_order=[["mod_a"], ["mod_b"]],
            tech_stack="Python 3.13",
            domain="coding",
        )
        task_a = ParallelTask("module_0", "implement alpha", ModelRole.FAST)
        task_b = ParallelTask("module_1", "implement beta", ModelRole.FAST)
        collab.state = CollaborationState("build app")
        await collab._execute_module(task_a, mod_a, "build app", "SHARED_PARALLEL_CTX")
        collab.state.record_change("[fast] 创建 a.py")
        collab.state.add_discovery("mod_a (fast)", "interface", "use utf-8")
        await collab._execute_module(task_b, mod_b, "build app", "SHARED_PARALLEL_CTX")

        msgs_a = fast_stream.await_args_list[0].kwargs["messages"]
        msgs_b = fast_stream.await_args_list[1].kwargs["messages"]
        self.assertEqual(msgs_a[0].role, Role.SYSTEM)
        self.assertEqual(msgs_b[0].role, Role.SYSTEM)
        self.assertEqual(msgs_a[0].content, msgs_b[0].content)
        self.assertIn("SHARED_PARALLEL_CTX", msgs_a[0].content)
        self.assertNotIn("mod_a", msgs_a[0].content)
        self.assertNotIn("mod_b", msgs_a[0].content)
        self.assertIn("mod_a", msgs_a[1].content)
        self.assertIn("mod_b", msgs_b[1].content)
        self.assertIn("use utf-8", msgs_b[1].content)
