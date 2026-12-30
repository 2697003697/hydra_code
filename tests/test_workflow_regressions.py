"""文件提交、检查点、一轮会话和 Web 设置的组合操作回归测试。"""

import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from hydra_code import stats
from hydra_code.chat import ChatSession
from hydra_code.clients.base import Message, Role, ToolCall
from hydra_code.codebase.mentions import expand_at_mentions
from hydra_code.config import Config, ModelProfile, save_config, load_config
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import ToolRegistry, get_default_tools, file_tools
from hydra_code.tools.checkpoints import MAX_SNAPSHOT_FILE_BYTES, MAX_DIR_SNAPSHOT_FILES
from hydra_code.web.server import create_app
from tests.test_mode_stability import make_agent, reply


class TemporaryWorkspace:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="hydra-review-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "project"
        self.root.mkdir()
        old = os.environ.get("HYDRA_HOME")
        os.environ["HYDRA_HOME"] = str(Path(tmp.name) / "home")
        if old is None:
            self.addCleanup(os.environ.pop, "HYDRA_HOME", None)
        else:
            self.addCleanup(os.environ.__setitem__, "HYDRA_HOME", old)
        encoder = patch("hydra_code.memory._get_encoder", return_value=None)
        encoder.start()
        self.addCleanup(encoder.stop)
        stats.reset_session_stats()
        self.addCleanup(stats.reset_session_stats)
        self.cfg = Config(single_model_mode=True, default_work_mode="fast", max_tokens=4096)


class FileChecks(TemporaryWorkspace, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.tools = ToolRegistry(auto_approve=True)
        self.addAsyncCleanup(self.tools.aclose)
        for tool in get_default_tools():
            self.tools.register(tool)
        self.tools.begin_turn("review")
        self.cp = self.tools.checkpoints

    async def call(self, name, **args):
        return await self.tools.execute(ToolCall("test", name, args), str(self.root), "fast")

    async def ok(self, name, **args):
        res = await self.call(name, **args)
        self.assertTrue(res.success, res.error)
        return res

    async def test_undo_preserves_external_file(self):
        src = self.root / "src"
        src.mkdir()
        for n in range(MAX_DIR_SNAPSHOT_FILES + 1):
            (src / str(n)).write_bytes(b"x")
        await self.ok("copy_file", source="src", destination="copy")
        manual = self.root / "copy" / "mine.txt"
        manual.write_bytes(b"handwritten")
        success, logs = self.cp.undo()
        self.assertFalse(success, logs)
        self.assertEqual(manual.read_bytes(), b"handwritten")

    async def test_quarantine_failure_preserves_only_copy(self):
        big = self.root / "big.bin"
        big.write_bytes(b"X" * (MAX_SNAPSHOT_FILE_BYTES + 1))
        with patch.object(self.cp, "quarantine_path", return_value=None):
            res = await self.call("delete_file", file_path=big.name)
        if res.success:
            self.cp.undo()
        self.assertTrue(big.exists(), res.output)
        self.assertEqual(big.stat().st_size, MAX_SNAPSHOT_FILE_BYTES + 1)

    async def test_cancellation_preserves_undo(self):
        began, release, finished = threading.Event(), threading.Event(), threading.Event()
        original = file_tools._atomic_write_text

        def delayed_write(*args, **kwargs):
            began.set()
            if not release.wait(5):
                raise TimeoutError("test barrier")
            try:
                original(*args, **kwargs)
            finally:
                finished.set()

        with patch.object(file_tools, "_atomic_write_text", side_effect=delayed_write):
            job = asyncio.create_task(self.call("write_file", file_path="late.txt", content="late"))
            try:
                self.assertTrue(await asyncio.to_thread(began.wait, 5))
                job.cancel()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(job, 5)
            self.assertTrue(finished.is_set(), "取消任务应等待正在执行的文件操作完成")
        if (self.root / "late.txt").exists():
            self.assertTrue(self.cp.undo()[0], "取消后写入已落盘，却没有可恢复的检查点")
            self.assertFalse((self.root / "late.txt").exists())

    async def test_cancel_after_disk_commit_waits_for_checkpoint(self):
        entered, release = threading.Event(), threading.Event()
        original = self.cp.mark_mutated

        def delayed_checkpoint(paths):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test barrier")
            original(paths)

        with (
            patch.object(self.cp, "mark_mutated", side_effect=delayed_checkpoint),
            patch("hydra_code.tools.base.ui.print_tool_result") as output,
        ):
            job = asyncio.create_task(self.call("write_file", file_path="done.txt", content="done"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                job.cancel()
                await asyncio.sleep(0)
                job.cancel()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(job, 5)
            self.assertTrue(output.call_args.args[1])
            self.assertIn("/undo", output.call_args.args[2])
        self.assertEqual((self.root / "done.txt").read_bytes(), b"done")
        self.assertTrue(self.cp.undo()[0])
        self.assertFalse((self.root / "done.txt").exists())

    async def test_concurrent_writers_cannot_commit_the_same_version_twice(self):
        target = self.root / "doc.txt"
        target.write_bytes(b"start")
        await self.ok("read_file", file_path=target.name)
        original = self.tools._prepare_write
        ready = threading.Barrier(2, timeout=5)

        def prepare(*args):
            version = original(*args)
            ready.wait()
            return version

        with patch.object(self.tools, "_prepare_write", side_effect=prepare):
            results = await asyncio.gather(*(
                self.call("write_file", file_path=target.name, content=value)
                for value in ("first", "second")
            ))
        self.assertEqual(sum(result.success for result in results), 1)
        self.assertIn(target.read_bytes(), (b"first", b"second"))
        self.assertTrue(self.cp.undo()[0])
        self.assertEqual(target.read_bytes(), b"start")

    async def test_new_target_appears_during_confirmation(self):
        self.tools.permission_mode = "review"
        target = self.root / "later.txt"

        async def confirm(*args):
            target.write_bytes(b"new file")
            self.tools.mark_file_read(target.name, str(self.root))
            return "once"

        with patch("hydra_code.tools.base.ui.confirm_tool", side_effect=confirm):
            result = await self.call("write_file", file_path=target.name, content="AI edit")
        self.assertFalse(result.success)
        self.assertEqual(target.read_bytes(), b"new file")
        self.assertEqual(self.cp.checkpoint_count, 0)

    async def test_refuse_stale_overwrite_after_confirmation(self):
        self.tools.permission_mode = "review"
        target = self.root / "doc.txt"
        target.write_bytes(b"start")
        await self.ok("read_file", file_path=target.name)

        async def confirm(*args, **kwargs):
            target.write_bytes(b"my external edit")
            return "once"

        with patch("hydra_code.tools.base.ui.confirm_tool", side_effect=confirm):
            result = await self.call("write_file", file_path=target.name, content="AI edit")
        self.assertFalse(result.success)
        self.assertEqual(self.cp.checkpoint_count, 0)
        self.assertEqual(target.read_bytes(), b"my external edit")

    async def test_undo_new_dir_and_child(self):
        await self.ok("create_directory", directory_path="src")
        await self.ok("write_file", file_path="src/app.py", content="pass")
        success, logs = self.cp.undo()
        self.assertTrue(success, logs)
        self.assertFalse((self.root / "src").exists())

    async def test_undo_move_then_delete(self):
        payload = b"x" * (MAX_SNAPSHOT_FILE_BYTES + 1)
        (self.root / "a.bin").write_bytes(payload)
        await self.ok("move_file", source="a.bin", destination="b.bin")
        await self.ok("delete_file", file_path="b.bin")
        success, logs = self.cp.undo()
        self.assertTrue(success, logs)
        self.assertEqual((self.root / "a.bin").read_bytes(), payload)

    async def test_large_text_read_then_edit(self):
        target = self.root / "large.txt"
        target.write_bytes(b"abc\n" + b"abcdefgh\n" * 225000)
        await self.ok("read_file", file_path=target.name, limit=1)
        await self.ok("edit_file", file_path=target.name, old_content="abc\n", new_content="def\n")
        self.assertTrue(target.read_bytes().startswith(b"def\n"))

    async def test_keep_original_line_endings(self):
        target = self.root / "doc.txt"
        target.write_bytes(b"abc\r\ndef\r\n")
        await self.ok("read_file", file_path=target.name)
        await self.ok("edit_file", file_path=target.name, old_content="abc", new_content="xyz")
        self.assertEqual(target.read_bytes(), b"xyz\r\ndef\r\n")

    async def test_utf16_bom_text(self):
        target = self.root / "doc.txt"
        target.write_text("hello", encoding="utf-16")
        res = await self.ok("read_file", file_path=target.name)
        self.assertIn("hello", res.output)

    async def test_unicode_bom_and_mixed_endings_survive_batch_edit(self):
        before = "开始\r\nalpha\r\nbeta\n  gamma  \r\n最后一行"
        after = "开始\r\nfirst\r\nsecond\nthird\r\n最后一行"
        for codec in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            with self.subTest(codec=codec):
                target = self.root / f"{codec}.txt"
                target.write_bytes(("\ufeff" + before).encode(codec))
                text, _ = expand_at_mentions("@" + target.name, self.root)
                self.assertIn("最后一行", text)
                await self.ok("read_file", file_path=target.name)
                await self.ok("edit_file", file_path=target.name, edits=[
                    {"old_content": "alpha\nbeta", "new_content": "first\nsecond"},
                    {"old_content": "\tgamma", "new_content": "third"},
                ])
                self.assertEqual(target.read_bytes(), ("\ufeff" + after).encode(codec))
                diff = self.cp.get_latest_diff(str(self.root))[-1][2]
                self.assertIn("+first", diff)


class ChatChecks(TemporaryWorkspace, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.session = ChatSession(self.cfg, str(self.root), interactive=False)
        self.addAsyncCleanup(self.session.aclose)

    async def test_count_current_turn_in_budget(self):
        role = self.cfg.role_configs["fast"]
        role.context_window = 8192
        role.max_tokens = 1024
        self.session.messages = [
            Message(Role.SYSTEM, "short system prompt"), Message(Role.USER, "history"),
            Message(Role.ASSISTANT, "ha" * 4300), Message(Role.USER, "now" * 3000),
        ]
        output = self.session._get_compact_messages()
        tokens = sum(self.session._message_tokens(m) for m in output)
        self.assertLessEqual(tokens + role.max_tokens, role.context_window)
        self.assertEqual(output[-1].content, self.session.messages[-1].content)

    async def test_restore_permission_after_temporary_plan(self):
        fast, _ = make_agent(ModelRole.FAST, reply("plan"))
        self.session.coordinator.agents = {ModelRole.FAST: fast}
        self.session.permission_mode = "turbo"
        self.assertEqual(await self.session.generate_plan("task"), "plan")
        self.assertEqual(self.session.permission_mode, "turbo")

    async def test_cancel_marks_todo_finished(self):
        todo = {"items": [{"id": "1", "content": "work", "status": "in_progress"}]}
        fast, _ = make_agent(ModelRole.FAST, reply(None, ToolCall("t1", "todo_write", todo)),
                             asyncio.CancelledError())
        self.session.coordinator.agents = {ModelRole.FAST: fast}
        with self.assertRaises(asyncio.CancelledError):
            await self.session.process_message("task")
        items = self.session.coordinator.tool_registry.get("todo_write").todo_list.items
        self.assertFalse(any(item.status.value == "in_progress" for item in items))


class WebChecks(TemporaryWorkspace, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cfg.models["sample"] = ModelProfile(name="sample", provider="openai",
            base_url="https://example.test", model_name="initial")
        save_config(self.cfg)
        app = create_app(config=self.cfg, working_dir=self.root, bootstrap_token="local-test")
        self.state = app.state.workbench
        self.client = TestClient(app, base_url="http://127.0.0.1:8765")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        auth = self.client.post("/api/auth/bootstrap", json={"token": "local-test"})
        auth.raise_for_status()
        self.client.headers["Authorization"] = f"Bearer {auth.json()['session_token']}"

    def plan(self, *responses):
        self.client.put("/api/session/mode", json={"permission_mode": "plan"}).raise_for_status()
        fast, _ = make_agent(ModelRole.FAST, *responses)
        self.state.session.coordinator.agents = {ModelRole.FAST: fast}
        ticket = self.client.post("/api/auth/ws-ticket").json()["ticket"]
        headers = {"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"}
        with self.client.websocket_connect(f"/ws/session?ticket={ticket}", headers=headers) as ws:
            ws.receive_json()
            ws.send_json({"type": "plan_request", "content": "task"})
            while True:
                ev = ws.receive_json()
                if ev["type"] == "plan_confirm_request":
                    ws.send_json({"type": "plan_response", "request_id": ev["request_id"],
                                  "action": "execute", "text": ""})
                elif ev["type"] == "turn_complete":
                    return ev

    def test_plan_uses_updated_mode(self):
        self.client.put("/api/session/mode", json={"permission_mode": "turbo"}).raise_for_status()
        self.client.put("/api/settings", json={"auto_approve": False}).raise_for_status()
        self.assertEqual(self.state.session.permission_mode, "review")
        self.plan(reply("plan"), reply("done"))
        self.assertEqual(self.state.session.permission_mode, "review")

    def test_rejected_update_not_saved_later(self):
        res = self.client.put("/api/models/sample", json={"model_name": "new",
                                                          "api_key_ref": "malformed"})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.state.config.models["sample"].model_name, "initial")
        self.client.put("/api/settings", json={"temperature": 0.2}).raise_for_status()
        self.assertEqual(load_config().models["sample"].model_name, "initial")

    def test_settings_failure_rolled_back_for_all_consumers(self):
        with patch("hydra_code.web.server.save_config", side_effect=OSError("save failed")):
            res = self.client.put("/api/settings", json={"max_tokens": 1234})
        self.assertEqual(res.status_code, 400)
        s = self.state.session
        self.assertEqual([obj.config.max_tokens for obj in (self.state, s, s.coordinator)],
                         [4096, 4096, 4096])

    def test_plan_error_is_not_executable(self):
        complete = self.plan(RuntimeError("planner unavailable"), reply("still executing"))
        self.assertIn("planner unavailable", complete.get("error") or "", complete)

    def test_resume_separates_stats(self):
        session = self.state.session
        session.messages.append(Message(role=Role.USER, content="first"))
        old_id = session.session_id
        self.assertIsNotNone(session.save_to_store())
        self.client.post("/api/session/new").raise_for_status()
        with self.state.session.usage.activate():
            stats.record_call("fast")
        self.assertEqual(self.client.get("/api/stats").json()["session"]["total_calls"], 1)
        res = self.client.post(f"/api/sessions/{old_id}/resume", json={})
        res.raise_for_status()
        self.assertEqual(res.json()["state"]["stats"]["total_calls"], 0)
