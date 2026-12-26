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
from hydra_code.orchestration.roles import ModelRole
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
            with patch.dict(os.environ, {"HYDRA_HOME": str(home_dir)}):
                cfg = Config(verify_after_edit=False)
                save_config(cfg)
                reloaded = parse_config({"verify_after_edit": False})
                self.assertFalse(reloaded.verify_after_edit)

                app = create_app(config=Config(), working_dir=work_dir, bootstrap_token="tok-verify")
                client = TestClient(app, base_url="http://127.0.0.1:8765")
                client.get("/api/auth/bootstrap?token=tok-verify")
                r_upd = client.put("/api/settings", json={"verify_after_edit": False})
                self.assertEqual(r_upd.status_code, 200)
                self.assertFalse(r_upd.json()["config"]["settings"]["verify_after_edit"])
