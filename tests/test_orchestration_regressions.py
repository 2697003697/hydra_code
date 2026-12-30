"""按实际角色窗口组装请求，按最终落盘结果判定并行整合。"""

import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from hydra_code.chat import ChatSession
from hydra_code.clients import Message, Role, ToolCall, ToolDefinition
from hydra_code.memory import count_tokens
from hydra_code.orchestration.leader import LeaderCollaborator
from hydra_code.orchestration.parallel import (
    CollaborationState, ModuleSpec, ParallelCollaborator, ParallelTask, TaskStatus,
)
from hydra_code.orchestration.roles import ModelRole
from hydra_code.orchestration.utils import _estimate_message_tokens, clip_tool_output, guard_messages_for_window
from hydra_code.tools import ToolResult
from tests.test_mode_stability import make_agent, reply
from tests.test_workflow_regressions import TemporaryWorkspace


class RequestBudgetTests(TemporaryWorkspace, IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.session = ChatSession(self.cfg, str(self.root), interactive=False)
        self.addAsyncCleanup(self.session.aclose)
        self.registry = self.session.coordinator.tool_registry
        self.registry.auto_approve = True

    @staticmethod
    def long_results():
        return [
            Message(Role.SYSTEM, "system"),
            Message(Role.USER, "actual task"),
            reply(None, ToolCall("a", "read_file", {}), ToolCall("b", "read_file", {})),
            Message(Role.TOOL, "a" * 7500, tool_call_id="a"),
            Message(Role.TOOL, "b" * 7500, tool_call_id="b"),
        ]

    def test_large_latest_group_keeps_task_and_both_results_within_budget(self):
        messages = self.long_results()
        guarded = guard_messages_for_window(messages, 8192)
        self.assertLessEqual(sum(map(_estimate_message_tokens, guarded)), int(8192 * 0.72))
        self.assertEqual(guarded[:3], messages[:3])
        self.assertEqual([m.tool_call_id for m in guarded[3:]], ["a", "b"])
        self.assertTrue(all("截断" in m.content for m in guarded[3:]))
        self.assertEqual(len(messages[-1].content), 7500)

    async def test_actual_leader_and_worker_requests_reserve_schema_and_reply(self):
        agent, stream = make_agent(ModelRole.OPUS, reply("ok"), reply("ok"))
        agent.context_window = 2048
        leader = LeaderCollaborator({agent.role: agent}, self.registry, str(self.root), interactive=False)
        tools = [ToolDefinition("read_file", "d" * 1700, {"type": "object"})]
        messages = self.long_results() + [Message(Role.USER, "revision")]
        prepared = leader._prepare_leader_messages(messages, context_window=agent.context_window)
        self.assertLessEqual(sum(map(_estimate_message_tokens, prepared)), int(agent.context_window * 0.72))
        for worker in (False, True):
            await leader._call_agent(agent, messages, tools, is_worker=worker)
            sent = stream.await_args.kwargs
            self.assertEqual([m.content for m in sent["messages"] if m.role == Role.USER],
                             ["actual task", "revision"])
            schema_size = count_tokens(json.dumps([t.to_dict() for t in tools], separators=(",", ":")))
            used = sum(map(_estimate_message_tokens, sent["messages"])) + schema_size
            self.assertGreater(sent["max_tokens"], 0)
            self.assertLessEqual(used + sent["max_tokens"], agent.context_window)

    def test_old_and_recent_outputs_preserve_page_and_spill_hints_within_budget(self):
        footer = "[第 1-78 行 / 共 2000 行, 下一页: offset=79]"
        page = Message(Role.TOOL, "首行" + "x" * 7500 + "\n\n" + footer, tool_call_id="a")
        discovery = Message(Role.TOOL, page.content + "\n\n[新共享发现]\n" + "信" * 400, tool_call_id="a")
        spill = ToolResult(True, "命令开头" + "x" * 10000 + "报错结尾")
        self.registry._spill_large_output("a", spill)
        output = spill.to_message("a")
        for tool, hint in [(page, footer), (discovery, footer), (output, spill.metadata["spill_path"])]:
            for keep in (0, 4):
                with self.subTest(keep=keep, hint=hint):
                    messages = [
                        Message(Role.SYSTEM, "系统"), Message(Role.USER, "任务"),
                        reply(None, ToolCall("a", "read_file", {})), tool,
                    ]
                    guarded = guard_messages_for_window(messages, 2048, keep_recent_tools=keep)
                    self.assertLessEqual(sum(map(_estimate_message_tokens, guarded)), int(2048 * 0.72))
                    self.assertIn(hint, guarded[-1].content)
                    self.assertIn("截断", guarded[-1].content)
                    if tool is output:
                        self.assertIn("报错结尾", guarded[-1].content)
                        self.assertIn("read_file", guarded[-1].content)
        for limit in (0, 1, 10, 37, 300):
            self.assertLessEqual(len(clip_tool_output(output, limit)), limit)
        for recent in (False, True):
            clipped = clip_tool_output(page, len(footer) + 26, recent=recent)
            self.assertTrue(clipped.endswith(footer))
            self.assertLessEqual(len(clipped), len(footer) + 26)

    async def test_budget_errors_are_reported_by_leader_and_parallel_repair(self):
        opus, stream = make_agent(ModelRole.OPUS)
        opus.context_window = 2048
        lead = LeaderCollaborator({opus.role: opus}, self.registry, str(self.root), interactive=False)
        result = await lead.execute("执行", context="溢出" * 5000)
        self.assertIn("上下文窗口", result)
        self.assertEqual(lead.last_error, result)
        stream.assert_not_awaited()

        opus, stream = make_agent(ModelRole.OPUS, reply("分析" * 2800), reply("整合"))
        opus.context_window = 4096
        par = ParallelCollaborator({opus.role: opus}, self.registry, str(self.root), interactive=False)
        par.state = CollaborationState("执行")
        mod = ModuleSpec("模块", "说明", "接口", ModelRole.OPUS)
        par.architecture = SimpleNamespace(modules=[mod], interfaces={}, tech_stack="")
        task = ParallelTask("module_0", "说明", ModelRole.OPUS, TaskStatus.FAILED)
        par.tasks = {task.id: task}
        await par._integrate_modules("执行", "")
        self.assertGreaterEqual(stream.await_args_list[0].kwargs["max_tokens"], 2800)
        self.assertIn("上下文窗口", task.record.error)
        self.assertTrue(par.last_error)
        self.assertEqual(task.status, TaskStatus.FAILED)

    async def test_parallel_module_preserves_page_when_receiving_shared_discovery(self):
        (self.root / "file.txt").write_text("abc\n" * 30, encoding="utf-8")
        agent, stream = make_agent(ModelRole.FAST)
        par = ParallelCollaborator({agent.role: agent}, self.registry, str(self.root), interactive=False)
        par.state = CollaborationState("检查文件")
        mod = ModuleSpec("模块", "说明", "接口", agent.role)
        par.architecture = SimpleNamespace(modules=[mod], interfaces={}, tech_stack="")
        task = ParallelTask("module_0", "说明", agent.role)
        par.tasks = {task.id: task}

        async def on_model_request(**kwargs):
            if stream.await_count == 1:
                par.state.add_discovery("其他模块", "info", "消息" * 200)
                return reply(None, ToolCall("a", "read_file", {"file_path": "file.txt", "limit": 10}))
            return reply("完成")

        stream.side_effect = on_model_request
        await par._execute_module(task, mod, "检查文件", "")
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        sent = stream.await_args.kwargs["messages"]
        tool = next(m for m in sent if m.tool_call_id == "a")
        self.assertTrue(tool.content.endswith("下一页: offset=11]"))
        self.assertTrue(any("[新共享发现]" in (m.content or "") for m in sent))

    async def test_parallel_module_repair_and_integration_use_returned_range(self):
        (self.root / "file.txt").write_text("abc\n" * 30, encoding="utf-8")
        for stage in ("module", "repair", "integration"):
            calls = [reply(None, ToolCall(
                str(i), "read_file", {"file_path": "file.txt", "limit": 100 + i}
            )) for i in range(5)]
            if stage == "repair":
                calls.insert(0, reply("诊断"))
            agent, stream = make_agent(ModelRole.OPUS, *calls, reply("完成"))
            par = ParallelCollaborator({agent.role: agent}, self.registry, str(self.root), interactive=False)
            par.state = CollaborationState("检查文件")
            mod = ModuleSpec("模块", "说明", "接口", agent.role)
            par.architecture = SimpleNamespace(modules=[mod], interfaces={}, tech_stack="")
            task = ParallelTask("module_0", "说明", agent.role)
            par.tasks = {task.id: task}
            with self.subTest(stage=stage):
                if stage == "module":
                    await par._execute_module(task, mod, "检查文件", "")
                elif stage == "repair":
                    task.status = TaskStatus.FAILED
                    await par._repair_module(task, mod, "检查文件", "")
                else:
                    task.status = TaskStatus.COMPLETED
                    await par._integrate_modules("检查文件", "")
                self.assertEqual(stream.await_count, 5 if stage == "repair" else 4)
                self.assertIn("循环", par.last_error if stage == "integration" else task.record.error)

    async def test_auto_keeps_request_before_nudge_and_does_not_send_if_it_cannot_fit(self):
        agent, stream = make_agent(ModelRole.FAST, reply("done"))
        coord = self.session.coordinator
        self.cfg.role_configs["fast"].context_window = 1000
        messages = self.long_results()
        messages[1:1] = [Message(Role.USER, "old"), reply("previous")]
        messages.append(Message(Role.USER, "nudge"))
        await coord._call_agent_with_tools(agent, messages, [], task_index=3)
        sent = stream.await_args.kwargs["messages"]
        self.assertEqual([m.content for m in sent if m.role == Role.USER], ["actual task", "nudge"])
        self.assertEqual([m.tool_call_id for m in sent if m.role == Role.TOOL], ["a", "b"])
        await coord._call_agent_with_tools(agent, [Message(Role.USER, "x" * 5000)], [])
        self.assertIn("上下文窗口", coord._call_error)
        self.assertEqual(stream.await_count, 1)

    async def test_routing_and_parallel_planning_cap_output_without_tools(self):
        agent, stream = make_agent(ModelRole.FAST, reply("routed"), reply("planned"))
        coord = self.session.coordinator
        agent.context_window = self.cfg.role_configs["fast"].context_window = 1024
        messages = [Message(Role.USER, "task" * 180)]
        par = ParallelCollaborator({agent.role: agent}, self.registry, str(self.root), interactive=False)
        self.assertEqual(await coord._call_agent(agent, messages, use_live_stream=False), "routed")
        self.assertEqual(await par._call_agent(agent, messages, use_live_stream=False), ("planned", None))
        for call in stream.await_args_list:
            sent = call.kwargs
            self.assertEqual(sent["messages"], messages)
            self.assertLessEqual(sum(map(_estimate_message_tokens, messages)) + sent["max_tokens"], 1024)

    async def test_deleted_or_moved_output_does_not_salvage_empty_directory(self):
        for tool, args in (
            ("delete_file", {"file_path": "pkg/temp.py"}),
            ("move_file", {"source": "pkg/temp.py", "destination": "elsewhere.py"}),
        ):
            with self.subTest(tool=tool):
                agent, _ = make_agent(
                    ModelRole.OPUS,
                    reply(None, ToolCall("w", "write_file", {"file_path": "pkg/temp.py", "content": "x"})),
                    reply(None, ToolCall("remove", tool, args)),
                    reply("done"),
                )
                par = ParallelCollaborator({agent.role: agent}, self.registry, str(self.root), interactive=False)
                par.state = CollaborationState("req")
                mod = ModuleSpec("pkg", "d", "i", ModelRole.FAST, target_files=["pkg"])
                par.architecture = SimpleNamespace(modules=[mod], interfaces={}, tech_stack="")
                task = ParallelTask(id="module_0", description="d", role=ModelRole.FAST, status=TaskStatus.FAILED)
                par.tasks = {"module_0": task}
                with patch.object(par, "_repair_module", new=AsyncMock()):
                    await par._integrate_modules("req", "ctx")
                self.assertEqual(list((self.root / "pkg").iterdir()), [])
                self.assertEqual(task.status, TaskStatus.FAILED)
                self.assertIn("未补齐", par.last_error)
