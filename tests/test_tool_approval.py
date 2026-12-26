"""Offline approval tests with real file tools and scripted model replies."""

import asyncio
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, create_autospec, patch

from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.config import Config
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import READ_ONLY_TOOLS, RunCommandTool, ToolResult, get_default_tools
from hydra_code.ui import ui


def reply(content=None, *calls):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls))


def write(name, call_id=None):
    return ToolCall(call_id or name, "write_file", {"file_path": name, "content": "new"})


class ToolApprovalTests(IsolatedAsyncioTestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.output = StringIO()
        capture = redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        encoder = patch("hydra_code.memory._get_encoder")
        encoder.start().return_value.encode.side_effect = list
        self.addCleanup(encoder.stop)
        self.session = ChatSession(Config(), root.name)
        self.registry = self.session.coordinator.tool_registry

    def agent(self, role, *replies):
        client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
        client.chat_stream.side_effect = replies
        self.session.coordinator.agents[role] = ModelAgent(role, role.value, client)
        return client.chat_stream

    def assert_denied(self, stream, call_id):
        messages = stream.await_args.kwargs["messages"]
        results = [m for m in messages if m.role == Role.TOOL and m.tool_call_id == call_id]
        self.assertEqual(len(results), 1)
        self.assertIn("denied by user", results[0].content)

    async def test_enter_executes_n_and_eof_deny(self):
        target = self.root / "existing.txt"
        target.write_text("old", encoding="utf-8")
        self.registry.mark_file_read(target.name, str(self.root))
        with patch("sys.stdin", StringIO("\nn\n")):
            with ui.live_monitor(ui.create_parallel_monitor(), refresh_per_second=4):
                allowed = await self.registry.execute(write("ok.txt"), str(self.root), "fast")
                denied = await self.registry.execute(write(target.name), str(self.root), "pro")
                missing = await self.registry.execute(write("eof.txt"), str(self.root), "opus")
        self.assertTrue(allowed.success)
        self.assertFalse(denied.success or missing.success)
        self.assertEqual((self.root / "ok.txt").read_text(encoding="utf-8"), "new")
        self.assertEqual(target.read_text(encoding="utf-8"), "old")
        self.assertFalse((self.root / "eof.txt").exists())
        rendered = self.output.getvalue()
        self.assertEqual(rendered.count("[Y/a/n]"), 3)
        self.assertIn("覆盖已有文件", rendered)
        self.assertIn("请求角色：pro", rendered)
        self.assertIn("existing.txt", rendered)
        self.assertIn("未收到确认", rendered)

    async def test_full_command_and_no_implicit_install_or_retry(self):
        command = "python -V " + "x" * 100 + " [bold]last[/bold]"
        call = ToolCall("cmd", "run_command", {"command": command, "auto_install": True})
        failed = (1, "ModuleNotFoundError: No module named 'example'")
        with patch.object(RunCommandTool, "_run_single_command", return_value=failed) as run:
            with patch("sys.stdin", StringIO("y\n")):
                result = await self.registry.execute(call, str(self.root), "sonnet")
            run.assert_awaited_once_with(command, str(self.root), 120)
        self.assertFalse(result.success)
        self.assertIn("ModuleNotFoundError", result.to_message("cmd").content)
        prompt = self.output.getvalue().split("[Y/a/n]")[0]
        self.assertIn("[bold]last[/bold]", prompt)
        self.assertIn("run_command", prompt)
        self.assertIn("工作目录", prompt)

    async def test_tiered_approval_readonly_skips_and_others_require_approval(self):
        expected_confirm_count = 0
        with patch.object(ui, "print_confirm", side_effect=KeyboardInterrupt) as confirm:
            for tool in get_default_tools():
                tool.execute = AsyncMock(return_value=ToolResult(True, "ok"))
                self.registry.register(tool)
                call = ToolCall("id", tool.name, {"auto_approve": True})
                result = await self.registry.execute(call, str(self.root), "fast")
                if tool.name in READ_ONLY_TOOLS:
                    self.assertTrue(result.success)
                    tool.execute.assert_awaited_once()
                else:
                    expected_confirm_count += 1
                    self.assertFalse(result.success)
                    tool.execute.assert_not_awaited()
        self.assertEqual(confirm.call_count, expected_confirm_count)

    async def test_session_allow_skips_standard_but_never_high_risk(self):
        target = self.root / "danger.txt"
        target.write_text("keep me", encoding="utf-8")

        # 第一次 run_command 选择 a（本会话允许）；第二次普通命令免确认；
        # 第三次高危命令与 delete_file 仍强制红色高危确认且回车默认拒绝。
        with patch.object(RunCommandTool, "_run_single_command", return_value=(0, "ok")) as run:
            with patch("sys.stdin", StringIO("a\n\n\n")):
                r1 = await self.registry.execute(
                    ToolCall("c1", "run_command", {"command": "echo hi"}), str(self.root), "fast"
                )
                r2 = await self.registry.execute(
                    ToolCall("c2", "run_command", {"command": "echo again"}), str(self.root), "fast"
                )
                r_high = await self.registry.execute(
                    ToolCall("c3", "run_command", {"command": "git reset --hard"}), str(self.root), "fast"
                )
                r_del = await self.registry.execute(
                    ToolCall("d1", "delete_file", {"file_path": target.name}), str(self.root), "fast"
                )

        self.assertTrue(r1.success and r2.success)
        self.assertEqual(run.await_count, 2)
        self.assertFalse(r_high.success)
        self.assertFalse(r_del.success)
        self.assertTrue(target.exists())
        rendered = self.output.getvalue()
        self.assertIn("高危预警", rendered)
        self.assertIn("[y/N]", rendered)
        self.assertIn("git reset --hard", rendered)

    async def test_all_registered_tools_skip_prompts_only_in_auto_approve_mode(self):
        self.session.auto_approve = True
        with patch.object(ui, "confirm_tool") as confirm:
            for tool in get_default_tools():
                tool.execute = AsyncMock(return_value=ToolResult(True, "ok"))
                self.registry.register(tool)
                result = await self.registry.execute(ToolCall("id", tool.name, {}), str(self.root), "pro")
                self.assertTrue(result.success)
                tool.execute.assert_awaited_once()
            confirm.assert_not_awaited()
        self.assertFalse(self.session.config.auto_approve)

    async def test_only_prompts_are_serialized(self):
        events = []
        both_started = asyncio.Event()
        active = 0

        async def confirm(role, name, args, working_dir):
            events.append("ask " + role)
            await asyncio.sleep(0)
            events.append("approved " + role)
            return True

        async def execute(args, working_dir):
            nonlocal active
            active += 1
            if active == 2:
                both_started.set()
            await both_started.wait()
            return ToolResult(True, "ok")

        with patch.object(ui, "confirm_tool", side_effect=confirm), patch.object(
            RunCommandTool, "execute", side_effect=execute
        ):
            calls = [self.registry.execute(ToolCall(r, "run_command", {"command": r}), str(self.root), r)
                     for r in ("fast", "pro")]
            results = await asyncio.wait_for(asyncio.gather(*calls), timeout=3)
        self.assertTrue(all(result.success for result in results))
        self.assertEqual(events, ["ask fast", "approved fast", "ask pro", "approved pro"])

    async def test_single_denial_preserves_ids_and_only_reprompts_on_new_turn(self):
        fast = self.agent(
            ModelRole.FAST,
            reply(None, write("x.py", "one"), ToolCall("unknown", "missing", {})),
            reply(None, write("x.py", "two")), reply("not written"),
            reply(None, write("x.py", "three")), reply("done"),
        )
        with patch.object(ui, "confirm_tool", side_effect=[False, True]) as confirm:
            await self.session.process_message("创建文件 x.py")
            self.assert_denied(fast, "one")
            self.assert_denied(fast, "two")
            self.assertTrue(any(m.tool_call_id == "unknown" and "Unknown tool" in m.content
                                for m in self.session.messages))
            self.assertFalse(self.session.work_history.files_created)
            self.assertFalse(self.session.memory.files_created)
            self.assertFalse((self.root / "x.py").exists())
            await self.session.process_message("请再试一次")
            self.assertEqual(confirm.await_count, 2)
        self.assertEqual(self.session.work_history.files_created, ["x.py"])
        self.assertTrue((self.root / "x.py").exists())

    async def test_auto_simple_and_leader_worker_enforce_approval(self):
        fast = self.agent(ModelRole.FAST, reply('{"complexity":"simple"}'),
                          reply(None, write("simple")), reply("done"))
        delegate = ToolCall("delegate", "delegate_task", {"worker_role": "pro", "task_description": "work"})
        take_over = ToolCall("take", "take_over", {"reason": "fix directly"})
        review = ToolCall("review", "review_task", {"task_id": "task_1", "approved": False})
        worker = self.agent(ModelRole.PRO, reply(None, write("worker")), reply("not written"), reply("still denied"))
        leader = self.agent(ModelRole.OPUS, reply(None, delegate, take_over, write("leader")),
                            reply(None, review), reply("任务完成"))
        with patch.object(ui, "confirm_tool", return_value=False) as confirm:
            self.session.set_mode("auto")
            await self.session.process_message("simple")
            self.session.set_mode("leader")
            await self.session.process_message("delegate")
        self.assertEqual([c.args[0] for c in confirm.await_args_list], ["fast", "pro", "opus"])
        for stream, name in [(fast, "simple"), (worker, "worker"), (leader, "leader")]:
            self.assert_denied(stream, name)
        self.assertFalse(any(self.root.iterdir()))

    async def test_parallel_implementation_repair_and_integration_require_approval(self):
        # A failing module (its model call raises) forces the existing repair path to run.
        plan = {"modules": [{"name": "a", "role": "fast"}, {"name": "b", "role": "pro"}],
                "execution_order": [["a", "b"]]}
        self.agent(ModelRole.PRO, RuntimeError("boom"))
        fast = self.agent(ModelRole.FAST, reply(None, write("module")), reply("not written"))
        opus = self.agent(ModelRole.OPUS, reply(json.dumps(plan)), reply("analysis"),
                          reply(None, write("repair")), reply("not repaired"),
                          reply(None, write("integrate")), reply("not integrated"))
        with patch.object(ui, "confirm_tool", return_value=False) as confirm:
            self.session.set_mode("parallel")
            await self.session.process_message("build")
        self.assertEqual([c.args[0] for c in confirm.await_args_list], ["fast", "opus", "opus"])
        self.assert_denied(fast, "module")
        for index, name in [(3, "repair"), (5, "integrate")]:
            results = [m for m in opus.await_args_list[index].kwargs["messages"] if m.role == Role.TOOL]
            self.assertEqual([m.tool_call_id for m in results], [name])
            self.assertIn("denied by user", results[0].content)
        self.assertFalse(any(self.root.iterdir()))
