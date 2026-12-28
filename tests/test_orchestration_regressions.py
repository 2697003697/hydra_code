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
from hydra_code.orchestration.utils import _estimate_message_tokens, guard_messages_for_window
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
