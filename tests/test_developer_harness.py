"""覆盖统一提示词内核、工具链画像、Read-before-Edit 护栏、edit_file 近似定位与改后验证提醒。"""

import json
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from hydra_code.chat import ChatSession
from hydra_code.clients.base import Message, Role, ToolCall
from hydra_code.codebase.context import detect_workspace_toolchain, get_smart_context
from hydra_code.config import Config, parse_config, save_config
from hydra_code.orchestration.coordinator import DynamicCoordinator
from hydra_code.orchestration.leader import LeaderCollaborator, SubTask
from hydra_code.orchestration.parallel import (
    ArchitecturePlan,
    ModuleSpec,
    ParallelCollaborator,
    ParallelTask,
    TaskStatus as ParallelTaskStatus,
)
from hydra_code.orchestration.roles import ModelRole
from hydra_code.orchestration.state import CollaborationState
from hydra_code.todo import TaskStatus as TodoStatus
from hydra_code.prompts import (
    build_leader_system_prompt,
    build_main_system_prompt,
    build_parallel_worker_system_prompt,
    build_plan_system_prompt,
    build_worker_system_prompt,
)
from hydra_code.tools import ToolRegistry, get_default_tools
from hydra_code.tools.command_tools import get_shell_syntax_rules
from hydra_code.tools.file_tools import EditFileTool
from hydra_code.ui import ui
from hydra_code.web.server import create_app

from tests.test_mode_stability import make_agent, reply


class PromptKernelTests(unittest.TestCase):
    def test_unified_prompts_contain_engineering_discipline_and_keep_static_prefix(self):
        rules = get_shell_syntax_rules()
        main_p = build_main_system_prompt(
            "C:/proj", rules, project_instructions="INST", codebase_context="CTX", memory_context="MEM"
        )
        self.assertLess(main_p.index("先读后改"), main_p.index("当前工作目录"))
        self.assertIn("并行", main_p)
        self.assertIn("专用工具优于 Shell", main_p)
        self.assertIn("todo_write", main_p)
        self.assertIn("PowerShell 5.1", main_p)
        self.assertNotIn("- get_file_info:", main_p)

        plan_p = build_plan_system_prompt("C:/proj", rules, "PLAN_CTX")
        self.assertIn("只读规划模式", plan_p)
        self.assertIn("PLAN_CTX", plan_p)

        leader_p = build_leader_system_prompt(
            leader_role_value="opus",
            user_request="req",
            working_dir="C:/proj",
            domain="coding",
            domain_instruction="d",
            intent="modify",
            intent_instruction="i",
            complexity="moderate",
            complexity_instruction="c",
            workers_profile="- fast",
            role_guide="guide",
            shell_rules=rules,
            context="L_CTX",
        )
        self.assertIn("[客观执行账单]", leader_p)
        self.assertIn("先读后改", leader_p)

        worker_p = build_worker_system_prompt(
            role_value="fast",
            working_dir="C:/proj",
            user_request="req",
            shell_rules=rules,
            context="W_CTX",
        )
        self.assertIn("acceptance_criteria", worker_p)
        self.assertNotIn("todo_write", worker_p)
        self.assertLess(worker_p.index("核心工程纪律"), worker_p.index("W_CTX"))

        p_worker = build_parallel_worker_system_prompt(
            role_value="pro",
            user_request="req",
            shell_rules=rules,
            collab_protocol="proto",
            context="P_CTX",
        )
        self.assertIn("核心工程纪律", p_worker)
        self.assertIn("share_discovery", p_worker)
        self.assertNotIn("todo_write", p_worker)


class ToolchainDetectionTests(unittest.TestCase):
    def test_detects_python_node_go_rust_and_git_branch(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / ".git" / "HEAD").write_text("ref: refs/heads/feat/harness\n", encoding="utf-8")
            venv_py = root / ".venv" / "Scripts" / "python.exe"
            venv_py.parent.mkdir(parents=True)
            venv_py.write_bytes(b"")
            (root / ".venv" / "Lib" / "site-packages" / "pytest").mkdir(parents=True)
            (root / "pyproject.toml").write_text('[project]\nname="demo"\n', encoding="utf-8")
            (root / "pnpm-lock.yaml").write_text("", encoding="utf-8")
            (root / "package.json").write_text(
                json.dumps({"scripts": {"test": "vitest", "build": "tsc", "dev": "vite"}}),
                encoding="utf-8",
            )
            (root / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
            (root / "Cargo.toml").write_text('[package]\nname="demo"\n', encoding="utf-8")

            hints = "\n".join(detect_workspace_toolchain(root))
            self.assertIn("feat/harness", hints)
            self.assertIn(".venv/Scripts/python.exe", hints)
            self.assertIn("-m pytest", hints)
            self.assertIn("pnpm", hints)
            self.assertIn("`test`", hints)
            self.assertIn("`build`", hints)
            self.assertIn("go test ./...", hints)
            self.assertIn("cargo test", hints)

            ctx_text = get_smart_context(root).get_lightweight_context()
            self.assertIn("## 开发环境与工具链", ctx_text)

    def test_detects_unittest_and_tolerates_corrupt_manifests(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            venv_py = root / ".venv" / "bin" / "python"
            venv_py.parent.mkdir(parents=True)
            venv_py.write_bytes(b"")
            (root / "pyproject.toml").write_text("[broken", encoding="utf-8")
            (root / "package.json").write_text("{broken", encoding="utf-8")

            hints = "\n".join(detect_workspace_toolchain(root))
            self.assertIn("unittest discover -s tests", hints)
            self.assertIn("npm", hints)


class ReadBeforeEditAndNearMatchTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = ToolRegistry(auto_approve=False, interactive=True)
        for tool in get_default_tools():
            self.registry.register(tool)

    async def test_blocks_blind_edit_before_confirm_and_allows_new_or_empty_files(self):
        existing = self.root / "app.py"
        existing.write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")
        empty = self.root / "empty.py"
        empty.write_text("", encoding="utf-8")

        with (
            patch.object(ui, "confirm_tool", new=AsyncMock(return_value=True)) as confirm,
            redirect_stdout(StringIO()),
        ):
            r_blind_edit = await self.registry.execute(
                ToolCall("e1", "edit_file", {"file_path": "app.py", "old_content": "alpha = 1", "new_content": "alpha = 9"}),
                str(self.root),
                "fast",
            )
            r_blind_write = await self.registry.execute(
                ToolCall("w1", "write_file", {"file_path": "app.py", "content": "overwrite"}),
                str(self.root),
                "fast",
            )
            self.assertFalse(r_blind_edit.success)
            self.assertIn("read_file", r_blind_edit.error)
            self.assertFalse(r_blind_write.success)
            self.assertIn("read_file", r_blind_write.error)
            confirm.assert_not_awaited()

            # 新建文件与空文件直接放行
            r_new = await self.registry.execute(
                ToolCall("wn", "write_file", {"file_path": "new.py", "content": "x = 1\n"}),
                str(self.root),
                "fast",
            )
            r_empty = await self.registry.execute(
                ToolCall("we", "write_file", {"file_path": "empty.py", "content": "y = 2\n"}),
                str(self.root),
                "fast",
            )
            self.assertTrue(r_new.success and r_empty.success)

            # mark_file_read（对应 @file 注入）或 read_file 后放行
            self.registry.mark_file_read("app.py", str(self.root))
            r_edit_ok = await self.registry.execute(
                ToolCall("e2", "edit_file", {"file_path": "app.py", "old_content": "alpha = 1", "new_content": "alpha = 9"}),
                str(self.root),
                "fast",
            )
            self.assertTrue(r_edit_ok.success)
            self.assertIn("第 1 行", r_edit_ok.output)

    async def test_edit_file_near_match_hint_guides_read_file(self):
        target = self.root / "sample.py"
        lines = [f"line_{i} = {i}" for i in range(1, 25)]
        lines[14] = "def compute_total_price(items, discount=0):"
        lines[15] = "    return sum(items) - discount"
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")

        res = await EditFileTool().execute(
            {
                "file_path": str(target),
                "old_content": "def compute_total_price(items, tax=0):\n    return sum(items) + tax",
                "new_content": "pass",
            },
            str(self.root),
        )
        self.assertFalse(res.success)
        self.assertIn("约第 15-16 行", res.error)
        self.assertIn("read_file(", res.error)
        self.assertIn("offset=10", res.error)


class VerifyAfterEditTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    async def test_single_model_nudges_once_for_code_only_and_respects_command_and_toggle(self):
        # 1. 写 .py 后未运行命令 -> 精确提醒一次，且不死循环
        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        fast, stream = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("w1", "write_file", {"file_path": "mod.py", "content": "x = 1\n"})),
            reply("已写好 mod.py。"),
            reply("已补充说明。"),
        )
        session.coordinator.agents = {ModelRole.FAST: fast}
        with redirect_stdout(StringIO()):
            await session.process_message("创建 mod.py")
        self.assertEqual(stream.await_count, 3)
        nudge_msgs = stream.await_args_list[2].kwargs["messages"]
        self.assertEqual(nudge_msgs[-1].role, Role.USER)
        self.assertIn("尚未运行验证命令", nudge_msgs[-1].content)

        # 2. 修改 .md 不触发提醒
        s_doc = ChatSession(cfg, str(self.root), interactive=False)
        fast_doc, stream_doc = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("wd", "write_file", {"file_path": "notes.md", "content": "hi\n"})),
            reply("已写好 notes.md。"),
        )
        s_doc.coordinator.agents = {ModelRole.FAST: fast_doc}
        with redirect_stdout(StringIO()):
            await s_doc.process_message("创建 notes.md")
        self.assertEqual(stream_doc.await_count, 2)

        # 3. 写 .py 后已跑 run_command 不触发提醒
        s_cmd = ChatSession(cfg, str(self.root), interactive=False)
        fast_cmd, stream_cmd = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("wc", "write_file", {"file_path": "ok.py", "content": "x = 1\n"})),
            reply(None, ToolCall("rc", "run_command", {"command": "echo verified"})),
            reply("已验证。"),
        )
        s_cmd.coordinator.agents = {ModelRole.FAST: fast_cmd}
        with redirect_stdout(StringIO()):
            await s_cmd.process_message("创建并验证 ok.py")
        self.assertEqual(stream_cmd.await_count, 3)

        # 4. verify_after_edit=False 或已达 max_turns 最后一轮不触发提醒
        cfg_off = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast", verify_after_edit=False)
        s_off = ChatSession(cfg_off, str(self.root), interactive=False)
        fast_off, stream_off = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("wo", "write_file", {"file_path": "off.py", "content": "x = 1\n"})),
            reply("完成。"),
        )
        s_off.coordinator.agents = {ModelRole.FAST: fast_off}
        with redirect_stdout(StringIO()):
            await s_off.process_message("创建 off.py")
        self.assertEqual(stream_off.await_count, 2)

        s_cap = ChatSession(cfg, str(self.root), interactive=False, max_turns=2)
        fast_cap, stream_cap = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("wp", "write_file", {"file_path": "cap.py", "content": "x = 1\n"})),
            reply("完成。"),
        )
        s_cap.coordinator.agents = {ModelRole.FAST: fast_cap}
        with redirect_stdout(StringIO()):
            await s_cap.process_message("创建 cap.py")
        self.assertEqual(stream_cap.await_count, 2)
        self.assertIsNone(s_cap.last_error)

    async def test_auto_quick_response_nudges_once_and_at_mention_marks_read(self):
        existing = self.root / "target.py"
        existing.write_text("value = 1\n", encoding="utf-8")
        cfg = Config(auto_approve=True, single_model_mode=False, default_work_mode="auto")
        session = ChatSession(cfg, str(self.root), interactive=False)
        fast, stream = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("e1", "edit_file", {"file_path": "target.py", "old_content": "value = 1", "new_content": "value = 2"})),
            reply("修改完成。"),
            reply("已补充说明。"),
        )
        coord = DynamicCoordinator(cfg, str(self.root), interactive=False)
        coord.agents = {ModelRole.FAST: fast}
        coord.tool_registry.mark_file_read("target.py", str(self.root))
        with redirect_stdout(StringIO()):
            await coord._quick_response("修改 target.py")
        self.assertEqual(stream.await_count, 3)
        self.assertIn("尚未运行验证命令", stream.await_args_list[2].kwargs["messages"][-1].content)
        self.assertEqual(existing.read_text(encoding="utf-8"), "value = 2\n")

        # process_message 中 @target.py 自动登记已读，可直接 edit_file
        session.coordinator.agents = {ModelRole.FAST: make_agent(ModelRole.FAST, reply("ok"))[0]}
        with redirect_stdout(StringIO()):
            await session.process_message("看看 @target.py")
        self.assertTrue(session.coordinator.tool_registry._read_snapshots)

    def test_verify_after_edit_yaml_and_web_settings(self):
        from fastapi.testclient import TestClient

        with TemporaryDirectory() as tmp:
            home_dir = Path(tmp) / "home"
            work_dir = Path(tmp) / "work"
            home_dir.mkdir()
            work_dir.mkdir()
            with patch.object(os, "environ", os.environ | {"HYDRA_HOME": str(home_dir)}):
                cfg = Config(verify_after_edit=False)
                save_config(cfg)
                reloaded = parse_config({"verify_after_edit": False})
                self.assertFalse(reloaded.verify_after_edit)

                app = create_app(config=Config(), working_dir=work_dir, bootstrap_token="tok-verify")
                client = TestClient(app, base_url="http://127.0.0.1:8765")
                auth = client.post("/api/auth/bootstrap", json={"token": "tok-verify"})
                client.headers["Authorization"] = f"Bearer {auth.json()['session_token']}"
                r_upd = client.put("/api/settings", json={"verify_after_edit": False})
                self.assertEqual(r_upd.status_code, 200)
                self.assertFalse(r_upd.json()["config"]["settings"]["verify_after_edit"])


class TodoIsolationAndLifecycleTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = ToolRegistry(auto_approve=True, interactive=False)
        for tool in get_default_tools():
            self.registry.register(tool)

    async def test_leader_and_parallel_exclude_todo_write(self):
        opus, _ = make_agent(ModelRole.OPUS, reply("ok"))
        pro, _ = make_agent(ModelRole.PRO, reply("ok"))
        leader = LeaderCollaborator(
            agents={ModelRole.OPUS: opus, ModelRole.PRO: pro},
            tool_registry=self.registry,
            working_dir=str(self.root),
            leader_role=ModelRole.OPUS,
            interactive=False,
        )
        self.assertNotIn("todo_write", [t.name for t in leader._build_leader_tools()])
        leader._taken_over = True
        self.assertNotIn("todo_write", [t.name for t in leader._build_leader_tools()])
        leader._taken_over = False
        self.registry.plan_mode = True
        self.assertNotIn("todo_write", [t.name for t in leader._build_leader_tools()])
        self.registry.plan_mode = False

        solo_leader = LeaderCollaborator(
            agents={ModelRole.OPUS: opus},
            tool_registry=self.registry,
            working_dir=str(self.root),
            leader_role=ModelRole.OPUS,
            interactive=False,
        )
        self.assertNotIn("todo_write", [t.name for t in solo_leader._build_leader_tools()])

        leader.tasks["t1"] = SubTask(id="t1", description="check", assigned_to=ModelRole.PRO)
        worker_tools_seen: list[list[str]] = []

        async def fake_leader_call(agent, messages, tools, monitor=None, task_id=None, is_worker=False):
            worker_tools_seen.append([t.name for t in tools])
            return reply("done")

        with patch.object(leader, "_call_agent", new=fake_leader_call), redirect_stdout(StringIO()):
            await leader._execute_worker_task("t1")
        self.assertEqual(len(worker_tools_seen), 1)
        self.assertNotIn("todo_write", worker_tools_seen[0])

        mod = ModuleSpec(name="m1", description="desc", interface="iface", role=ModelRole.PRO, target_files=["m1.py"])
        p_task = ParallelTask(id="module_0", description="desc", role=ModelRole.PRO)
        parallel = ParallelCollaborator(
            agents={ModelRole.OPUS: opus, ModelRole.PRO: pro},
            tool_registry=self.registry,
            working_dir=str(self.root),
            interactive=False,
        )
        parallel.state = CollaborationState("req")
        parallel.architecture = ArchitecturePlan(modules=[mod], interfaces={}, execution_order=[["m1"]])
        parallel.tasks = {"m1": p_task}

        parallel_tools_seen: list[list[str]] = []
        replies = iter([
            reply("module done"),
            reply("repair done"),
            reply("helper advice"),
            reply("integration report"),
        ])

        async def fake_parallel_call(agent, messages, tools, **_kwargs):
            parallel_tools_seen.append([t.name for t in tools])
            return next(replies), None

        with patch.object(parallel, "_call_agent_with_tools", new=fake_parallel_call), redirect_stdout(StringIO()):
            await parallel._execute_module(p_task, mod, "req", "ctx")
            await parallel._repair_module(p_task, mod, "req", "ctx")
            await parallel._handle_help_tool(
                p_task,
                mod,
                {"target_role": "opus", "question": "how?"},
                "ctx",
                p_task.record,
            )
            p_task.status = ParallelTaskStatus.COMPLETED
            await parallel._integrate_modules("req", "ctx")

        self.assertEqual(len(parallel_tools_seen), 4)
        for tool_names in parallel_tools_seen:
            self.assertNotIn("todo_write", tool_names)

    async def test_finalize_todo_and_begin_turn_reset(self):
        todo_tool = self.registry.get("todo_write")
        self.assertIsNotNone(todo_tool)

        with patch.object(ui, "print_todo_list") as emit_todo:
            self.assertFalse(self.registry.finalize_todo(succeeded=True))
            emit_todo.assert_not_called()

            res = await self.registry.execute(
                ToolCall(
                    "td1",
                    "todo_write",
                    {
                        "items": [
                            {"id": "1", "content": "done", "status": "completed"},
                            {"id": "2", "content": "active", "status": "in_progress"},
                            {"id": "3", "content": "todo", "status": "pending"},
                            {"id": "4", "content": "bad", "status": "failed"},
                            {"id": "5", "content": "skip", "status": "skipped"},
                        ]
                    },
                ),
                str(self.root),
                "fast",
            )
            self.assertTrue(res.success)
            emit_todo.reset_mock()

            self.assertTrue(self.registry.finalize_todo(succeeded=True))
            statuses = [item.status for item in todo_tool.todo_list.items]
            self.assertEqual(
                statuses,
                [
                    TodoStatus.COMPLETED,
                    TodoStatus.COMPLETED,
                    TodoStatus.COMPLETED,
                    TodoStatus.FAILED,
                    TodoStatus.SKIPPED,
                ],
            )
            emit_todo.assert_called_once_with(todo_tool.todo_list)

            emit_todo.reset_mock()
            self.assertFalse(self.registry.finalize_todo(succeeded=True))
            emit_todo.assert_not_called()

            await self.registry.execute(
                ToolCall(
                    "td2",
                    "todo_write",
                    {
                        "items": [
                            {"id": "1", "content": "done", "status": "completed"},
                            {"id": "2", "content": "active", "status": "in_progress"},
                            {"id": "3", "content": "todo", "status": "pending"},
                            {"id": "4", "content": "skip", "status": "skipped"},
                        ]
                    },
                ),
                str(self.root),
                "fast",
            )
            emit_todo.reset_mock()

            self.assertTrue(self.registry.finalize_todo(succeeded=False))
            statuses_fail = [item.status for item in todo_tool.todo_list.items]
            self.assertEqual(
                statuses_fail,
                [
                    TodoStatus.COMPLETED,
                    TodoStatus.FAILED,
                    TodoStatus.PENDING,
                    TodoStatus.SKIPPED,
                ],
            )
            emit_todo.assert_called_once_with(todo_tool.todo_list)

            self.registry.begin_turn("next")
            self.assertEqual(todo_tool.todo_list.items, [])


class StateFinalizationRegressionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = ToolRegistry(auto_approve=True, interactive=False)
        for tool in get_default_tools():
            self.registry.register(tool)

    async def test_parallel_todo_live_updates_fallback_salvage_and_cancel(self):
        import asyncio

        opus, _ = make_agent(ModelRole.OPUS, reply("ok"))
        pro, _ = make_agent(ModelRole.PRO, reply("ok"))
        parallel = ParallelCollaborator(
            agents={ModelRole.OPUS: opus, ModelRole.PRO: pro},
            tool_registry=self.registry,
            working_dir=str(self.root),
            interactive=False,
        )
        parallel.state = CollaborationState("req")
        mod = ModuleSpec(name="m1", description="desc", interface="iface", role=ModelRole.PRO, target_files=["m1.py"])
        p_task = ParallelTask(id="module_0", description="desc", role=ModelRole.PRO, status=ParallelTaskStatus.FAILED)
        parallel.architecture = ArchitecturePlan(modules=[mod], interfaces={}, execution_order=[["m1"]])
        parallel.tasks = {"module_0": p_task}
        parallel.todo_list.add_task(content="m1: desc", id="m1")

        # _update_todo_item 实时推送
        with patch.object(ui, "print_todo_list") as emit_todo:
            parallel._update_todo_item("m1", ParallelTaskStatus.IN_PROGRESS)
            emit_todo.assert_called_once_with(parallel.todo_list)
            self.assertEqual(parallel.todo_list.get_task("m1").status, TodoStatus.IN_PROGRESS)

        # 默认架构与解析失败降级架构都会推送 todo_list
        with patch.object(ui, "print_todo_list") as emit_todo, redirect_stdout(StringIO()):
            default_plan = parallel._create_default_architecture("req")
            self.assertEqual(len(default_plan.modules), 3)
            self.assertEqual(len(parallel.todo_list.items), 3)
            emit_todo.assert_called_once()

        with (
            patch.object(parallel, "_call_agent", new=AsyncMock(return_value=("not-json", None))),
            patch.object(ui, "print_todo_list") as emit_todo,
            redirect_stdout(StringIO()),
        ):
            fallback_plan = await parallel._design_architecture("req", "")
            self.assertEqual([m.name for m in fallback_plan.modules], ["core"])
            emit_todo.assert_called_once()

        # 整合阶段补齐失败模块全部 target_files 时同步将任务与 todo_list 置为 COMPLETED
        parallel.architecture = ArchitecturePlan(modules=[mod], interfaces={}, execution_order=[["m1"]])
        parallel.tasks = {"module_0": ParallelTask(id="module_0", description="desc", role=ModelRole.PRO, status=ParallelTaskStatus.FAILED)}
        parallel.todo_list.clear()
        parallel.todo_list.add_task(content="m1: desc", id="m1", status=TodoStatus.FAILED)

        async def fake_repair(task, module, user_request, context):
            return None

        salvage_calls = iter([
            reply(None, ToolCall("w1", "write_file", {"file_path": "m1.py", "content": "x = 1\n"})),
            reply("已补齐 m1.py。"),
        ])

        async def fake_int_call(agent, messages, tools, **_kwargs):
            return next(salvage_calls), None

        with (
            patch.object(parallel, "_repair_module", new=fake_repair),
            patch.object(parallel, "_call_agent_with_tools", new=fake_int_call),
            redirect_stdout(StringIO()),
        ):
            await parallel._integrate_modules("req", "")
        self.assertEqual(parallel.tasks["module_0"].status, ParallelTaskStatus.COMPLETED)
        self.assertEqual(parallel.todo_list.get_task("m1").status, TodoStatus.COMPLETED)
        self.assertIsNone(parallel.last_error)

        # execute() 收到 CancelledError 时将 IN_PROGRESS 清单项转为 FAILED 并推送
        async def fake_exec_cancel(user_request, context):
            parallel.todo_list.clear()
            parallel.todo_list.add_task(content="m1: desc", id="m1", status=TodoStatus.IN_PROGRESS)
            raise asyncio.CancelledError()

        with (
            patch.object(parallel, "_design_architecture", new=AsyncMock(return_value=parallel.architecture)),
            patch.object(parallel, "_parallel_execution", new=fake_exec_cancel),
            patch.object(ui, "print_todo_list") as emit_todo,
            redirect_stdout(StringIO()),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await parallel.execute("req", "")
        self.assertEqual(parallel.todo_list.get_task("m1").status, TodoStatus.FAILED)
        emit_todo.assert_called_once_with(parallel.todo_list)

    async def test_leader_edge_states_update_monitor_and_clear_detail(self):
        opus, _ = make_agent(ModelRole.OPUS, reply("ok"))
        pro, _ = make_agent(ModelRole.PRO, reply("ok"))
        leader = LeaderCollaborator(
            agents={ModelRole.OPUS: opus, ModelRole.PRO: pro},
            tool_registry=self.registry,
            working_dir=str(self.root),
            leader_role=ModelRole.OPUS,
            interactive=False,
        )
        monitor = ui.create_leader_monitor("opus", 5)

        # _handle_delegate 异常时标记任务 failed 并更新 detail
        with patch.object(leader, "_execute_worker_task", new=AsyncMock(side_effect=RuntimeError("boom"))):
            res = await leader._handle_delegate(
                {"worker_role": "pro", "task_description": "do work"},
                1,
                monitor,
            )
        self.assertIn("Error in delegation: boom", res)
        self.assertEqual(leader.tasks["task_1"].status, "failed")
        self.assertEqual(monitor.tasks["task_1"]["status"], "failed")
        self.assertEqual(monitor.tasks["task_1"]["detail"], "委派异常: boom")

        # 并行委派异常时清空旧 detail（如“思考中”）
        async def fail_after_detail(task_id, mon=None, **_kwargs):
            mon.update_task(task_id, "running", detail="思考中")
            raise RuntimeError("worker crash")

        with patch.object(leader, "_execute_worker_task", new=fail_after_detail):
            _, tool_msgs, _ = await leader._process_leader_tool_calls(
                [
                    ToolCall("d1", "delegate_task", {"worker_role": "pro", "task_description": "a", "target_files": ["a.py"]}),
                    ToolCall("d2", "delegate_task", {"worker_role": "pro", "task_description": "b", "target_files": ["b.py"]}),
                ],
                opus,
                2,
                monitor,
            )
        self.assertEqual(len(tool_msgs), 2)
        self.assertEqual(monitor.tasks["task_2"]["detail"], "执行异常: worker crash")
        self.assertEqual(monitor.tasks["task_3"]["detail"], "执行异常: worker crash")

        # Leader 调用异常与连续无动作停止都更新 phase
        captured_monitors = []
        orig_create = ui.create_leader_monitor

        def spy_create(*args, **kwargs):
            m = orig_create(*args, **kwargs)
            captured_monitors.append(m)
            return m

        with (
            patch.object(ui, "create_leader_monitor", side_effect=spy_create),
            patch.object(leader, "_call_agent", new=AsyncMock(side_effect=RuntimeError("api down"))),
            redirect_stdout(StringIO()),
        ):
            await leader.execute("req", "")
        self.assertEqual(captured_monitors[-1].phase, "Leader 调用失败")

        with (
            patch.object(ui, "create_leader_monitor", side_effect=spy_create),
            patch.object(leader, "_call_agent", new=AsyncMock(return_value=reply(""))),
            redirect_stdout(StringIO()),
        ):
            await leader.execute("req", "")
        self.assertEqual(captured_monitors[-1].phase, "已停止（未产出结果）")

        with (
            patch.object(ui, "create_leader_monitor", side_effect=spy_create),
            patch.object(leader, "_call_agent", new=AsyncMock(return_value=reply("嗯，我看看"))),
            redirect_stdout(StringIO()),
        ):
            await leader.execute("req", "")
        self.assertEqual(captured_monitors[-1].phase, "已结束")

    async def test_tool_cancel_emits_result_and_generate_plan_finalizes_todo(self):
        import asyncio
        from hydra_code.tools.base import Tool, ToolResult

        class _CancelTool(Tool):
            name = "slow_cancel_tool"
            description = "cancelable test tool"

            def get_definition(self):
                from hydra_code.clients.base import ToolDefinition
                return ToolDefinition(name=self.name, description=self.description, parameters={"type": "object", "properties": {}})

            async def execute(self, arguments, working_dir):
                raise asyncio.CancelledError()

        self.registry.register(_CancelTool())
        with patch.object(ui, "print_tool_result") as emit_res:
            with self.assertRaises(asyncio.CancelledError):
                await self.registry.execute(ToolCall("c1", "slow_cancel_tool", {}), str(self.root), "fast")
        emit_res.assert_called_once_with(
            "slow_cancel_tool",
            False,
            "已取消执行。",
            role="fast",
            call_id="c1",
        )

        # generate_plan 正常完成时将遗留 todo 收口为 completed；取消时将 in_progress 收口为 failed
        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        fast, _ = make_agent(
            ModelRole.FAST,
            reply(
                None,
                ToolCall(
                    "td1",
                    "todo_write",
                    {
                        "items": [
                            {"id": "1", "content": "调研", "status": "completed"},
                            {"id": "2", "content": "拟方案", "status": "in_progress"},
                        ]
                    },
                ),
            ),
            reply("## 执行方案\n1. 步骤一"),
        )
        session.coordinator.agents = {ModelRole.FAST: fast}
        todo_tool = session.coordinator.tool_registry.get("todo_write")
        with redirect_stdout(StringIO()):
            await session.generate_plan("做个规划")
        self.assertEqual([i.status for i in todo_tool.todo_list.items], [TodoStatus.COMPLETED, TodoStatus.COMPLETED])

        fast_cancel, _ = make_agent(
            ModelRole.FAST,
            reply(
                None,
                ToolCall(
                    "td2",
                    "todo_write",
                    {"items": [{"id": "1", "content": "调研", "status": "in_progress"}]},
                ),
            ),
            asyncio.CancelledError(),
        )
        session.coordinator.agents = {ModelRole.FAST: fast_cancel}
        with redirect_stdout(StringIO()):
            with self.assertRaises(asyncio.CancelledError):
                await session.generate_plan("再次规划")
        self.assertEqual([i.status for i in todo_tool.todo_list.items], [TodoStatus.FAILED])
