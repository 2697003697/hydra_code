"""针对回滚冲突保护、原子会话存储、越界符号链接防护与 Git 忽略/扫描的离线测试。"""

import json
import subprocess
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import create_autospec, patch

from rich.console import Console

from hydra_code import chat as chat_module
from hydra_code import cli, session_store
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.codebase import context as ctx_module
from hydra_code.codebase.ignore import GitIgnoreMatcher, list_git_workspace_files
from hydra_code.codebase.mentions import expand_at_mentions
from hydra_code.config import Config
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import ToolRegistry, get_default_tools
from hydra_code.tools.checkpoints import CheckpointManager
from hydra_code.tools.codebase_tools import SearchCodebaseTool
from hydra_code.tools.file_tools import CopyFileTool, SearchFilesTool


class CheckpointUndoConflictTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_undo_detects_external_modify_create_and_delete_without_popping(self):
        target_mod = self.root / "mod.txt"
        target_mod.write_text("v1", encoding="utf-8")
        target_del = self.root / "del.txt"
        target_del.write_text("orig", encoding="utf-8")
        target_new = self.root / "new.txt"

        mgr = CheckpointManager()
        mgr.begin_turn("edit")
        p1 = mgr.capture_before("write_file", {"file_path": str(target_mod)}, str(self.root))
        p2 = mgr.capture_before("delete_file", {"file_path": str(target_del)}, str(self.root))
        p3 = mgr.capture_before("write_file", {"file_path": str(target_new)}, str(self.root))
        target_mod.write_text("v2", encoding="utf-8")
        target_del.unlink()
        target_new.write_text("created", encoding="utf-8")
        mgr.mark_mutated(p1 + p2 + p3)

        # 模拟外部改动：修改、重建已删文件、删除新建文件
        target_mod.write_text("manual edit", encoding="utf-8")
        target_del.write_text("manual recreate", encoding="utf-8")
        target_new.unlink()

        ok, logs = mgr.undo(1)
        self.assertFalse(ok)
        self.assertEqual(mgr.checkpoint_count, 1)
        joined = "\n".join(logs)
        self.assertIn("mod.txt", joined)
        self.assertIn("del.txt", joined)
        self.assertIn("new.txt", joined)
        self.assertIn("--force", joined)
        self.assertEqual(target_mod.read_text(encoding="utf-8"), "manual edit")

        ok_force, _ = mgr.undo(1, force=True)
        self.assertTrue(ok_force)
        self.assertEqual(mgr.checkpoint_count, 0)
        self.assertEqual(target_mod.read_text(encoding="utf-8"), "v1")
        self.assertEqual(target_del.read_text(encoding="utf-8"), "orig")
        self.assertFalse(target_new.exists())

    def test_undo_keeps_checkpoint_on_write_error_and_partial_failure_retry(self):
        single = self.root / "single.txt"
        single.write_text("before", encoding="utf-8")
        mgr = CheckpointManager()
        mgr.begin_turn("single")
        paths = mgr.capture_before("write_file", {"file_path": str(single)}, str(self.root))
        single.write_text("after", encoding="utf-8")
        mgr.mark_mutated(paths)

        with patch("hydra_code.tools.checkpoints._atomic_write_bytes_under_root", side_effect=OSError("busy")):
            ok, logs = mgr.undo(1)
        self.assertFalse(ok)
        self.assertEqual(mgr.checkpoint_count, 1)
        self.assertIn("已保留", "\n".join(logs))

        ok_retry, _ = mgr.undo(1)
        self.assertTrue(ok_retry)
        self.assertEqual(mgr.checkpoint_count, 0)
        self.assertEqual(single.read_text(encoding="utf-8"), "before")

        file_a = self.root / "a.txt"
        file_b = self.root / "b.txt"
        file_a.write_text("a0", encoding="utf-8")
        file_b.write_text("b0", encoding="utf-8")
        mgr.begin_turn("multi")
        pa = mgr.capture_before("write_file", {"file_path": str(file_a)}, str(self.root))
        pb = mgr.capture_before("write_file", {"file_path": str(file_b)}, str(self.root))
        file_a.write_text("a1", encoding="utf-8")
        file_b.write_text("b1", encoding="utf-8")
        mgr.mark_mutated(pa + pb)

        from hydra_code.tools.checkpoints import _atomic_write_bytes_under_root

        fail_once = {"flag": True}

        def flaky_write(p: Path, data: bytes, root) -> None:
            if p == file_a and fail_once["flag"]:
                fail_once["flag"] = False
                raise OSError("locked")
            _atomic_write_bytes_under_root(p, data, root)

        with patch("hydra_code.tools.checkpoints._atomic_write_bytes_under_root", flaky_write):
            ok_partial, logs_partial = mgr.undo(1)
        self.assertFalse(ok_partial)
        self.assertEqual(mgr.checkpoint_count, 1)
        self.assertEqual(file_b.read_text(encoding="utf-8"), "b0")
        self.assertEqual(file_a.read_text(encoding="utf-8"), "a1")
        self.assertIn("已保留", "\n".join(logs_partial))

        ok_finish, _ = mgr.undo(1)
        self.assertTrue(ok_finish)
        self.assertEqual(mgr.checkpoint_count, 0)
        self.assertEqual(file_a.read_text(encoding="utf-8"), "a0")


class MoveDirectoryUndoTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _make_registry(self) -> ToolRegistry:
        registry = ToolRegistry(auto_approve=True)
        for tool in get_default_tools():
            registry.register(tool)
        return registry

    async def test_move_dir_with_nested_and_empty_subdirs_restores_all_bytes(self):
        src = self.root / "dir_a"
        (src / "nested").mkdir(parents=True)
        (src / "empty_sub").mkdir()
        (src / "x.txt").write_text("original", encoding="utf-8")
        (src / "nested" / "bin.dat").write_bytes(b"\x00\x01\x02hydra\xff")
        dst = self.root / "dir_b"

        registry = self._make_registry()
        registry.begin_turn("move dir")
        res = await registry.execute(
            ToolCall("m1", "move_file", {"source": str(src), "destination": str(dst)}),
            str(self.root),
            role="fast",
        )
        self.assertTrue(res.success)
        self.assertFalse(src.exists())
        self.assertTrue((dst / "x.txt").exists())

        ok, _ = registry.checkpoints.undo(1)
        self.assertTrue(ok)
        self.assertFalse(dst.exists())
        self.assertEqual((src / "x.txt").read_text(encoding="utf-8"), "original")
        self.assertEqual((src / "nested" / "bin.dat").read_bytes(), b"\x00\x01\x02hydra\xff")
        self.assertTrue((src / "empty_sub").is_dir())

    async def test_move_dir_into_existing_dir_and_same_path_keeps_existing_data(self):
        src = self.root / "src_mod"
        src.mkdir()
        (src / "a.txt").write_text("mod content", encoding="utf-8")
        existing_dst = self.root / "existing_dir"
        existing_dst.mkdir()
        (existing_dst / "keep.txt").write_text("do not delete", encoding="utf-8")

        registry = self._make_registry()
        registry.begin_turn("move into existing")
        res = await registry.execute(
            ToolCall("m2", "move_file", {"source": str(src), "destination": str(existing_dst)}),
            str(self.root),
            role="fast",
        )
        self.assertTrue(res.success)
        self.assertTrue((existing_dst / "src_mod" / "a.txt").exists())

        ok, _ = registry.checkpoints.undo(1)
        self.assertTrue(ok)
        self.assertFalse((existing_dst / "src_mod").exists())
        self.assertEqual((existing_dst / "keep.txt").read_text(encoding="utf-8"), "do not delete")
        self.assertEqual((src / "a.txt").read_text(encoding="utf-8"), "mod content")

        registry.begin_turn("move same")
        res_same = await registry.execute(
            ToolCall("m3", "move_file", {"source": str(src), "destination": str(src)}),
            str(self.root),
            role="fast",
        )
        if res_same.success and registry.checkpoints.checkpoint_count > 0:
            registry.checkpoints.undo(1)
        self.assertEqual((src / "a.txt").read_text(encoding="utf-8"), "mod content")

    async def test_deleted_dir_partial_restore_failure_retries_with_and_without_force(self):
        for use_force in (True, False):
            sub_root = self.root / ("case_force" if use_force else "case_normal")
            sub_root.mkdir()
            target = sub_root / "pkg"
            (target / "nested").mkdir(parents=True)
            (target / "empty_sub").mkdir()
            f1 = target / "nested" / "f1.txt"
            f2 = target / "nested" / "f2.bin"
            f1.write_text("file one", encoding="utf-8")
            f2.write_bytes(b"\x00\x01ok\xfe")

            registry = self._make_registry()
            registry.begin_turn("del dir")
            res = await registry.execute(
                ToolCall("d1", "delete_file", {"file_path": str(target)}),
                str(sub_root),
                role="fast",
            )
            self.assertTrue(res.success)
            self.assertFalse(target.exists())

            from hydra_code.tools.checkpoints import _atomic_write_bytes_under_root

            failed_once = {"flag": True}

            def fail_first_write(p: Path, data: bytes, root) -> None:
                if failed_once["flag"] and p.parent == target / "nested":
                    failed_once["flag"] = False
                    raise OSError("busy")
                _atomic_write_bytes_under_root(p, data, root)

            with patch("hydra_code.tools.checkpoints._atomic_write_bytes_under_root", fail_first_write):
                ok_fail, _ = registry.checkpoints.undo(1)
            self.assertFalse(ok_fail)
            self.assertTrue(target.is_dir())
            self.assertEqual(registry.checkpoints.checkpoint_count, 1)

            ok_retry, _ = registry.checkpoints.undo(1, force=use_force)
            self.assertTrue(ok_retry)
            self.assertEqual(registry.checkpoints.checkpoint_count, 0)
            self.assertEqual(f1.read_text(encoding="utf-8"), "file one")
            self.assertEqual(f2.read_bytes(), b"\x00\x01ok\xfe")
            self.assertTrue((target / "empty_sub").is_dir())


class NestedSessionValidationTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sessions_dir = Path(tmp.name) / "sessions"
        self.sessions_dir.mkdir()
        self.root = Path(tmp.name) / "proj"
        self.root.mkdir()

    def test_nested_corrupt_fields_rejected_and_load_is_atomic(self):
        bad_payloads = {
            "bad_max_tokens.json": {"memory": {"max_tokens": "broken"}, "messages": []},
            "bool_max_msgs.json": {"memory": {"max_messages": True}, "messages": []},
            "bad_mem_tok.json": {"memory": {"messages": [{"token_count": "NaN"}]}, "messages": []},
            "bad_wh_list.json": {"work_history": {"files_created": "not_list"}, "messages": []},
            "bad_tc.json": {"messages": [{"role": "user", "tool_calls": ["bad"]}]},
        }
        for name, body in bad_payloads.items():
            payload = dict(body)
            payload["working_dir"] = str(self.root)
            (self.sessions_dir / name).write_text(json.dumps(payload), encoding="utf-8")

        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        session.session_id = "orig-id"
        session.mode = "fast"
        session.messages = [Message(role=Role.USER, content="stay intact")]

        with patch.object(session_store, "get_sessions_dir", return_value=self.sessions_dir):
            items, corrupted = session_store.list_sessions_with_report(working_dir=str(self.root))
            self.assertEqual(items, [])
            self.assertEqual(set(corrupted), set(bad_payloads.keys()))
            ok, _ = session.load_from_store("")
            self.assertFalse(ok)
            self.assertEqual(session.session_id, "orig-id")

        with (
            patch.object(
                session_store,
                "load_session",
                return_value={"session_id": "corrupt-id", "mode": "opus", "messages": []},
            ),
            patch.object(session_store, "deserialize_memory", side_effect=ValueError("boom")),
        ):
            ok_atomic, msg_atomic = session.load_from_store("corrupt-id")
        self.assertFalse(ok_atomic)
        self.assertIn("未变更", msg_atomic)
        self.assertEqual(session.session_id, "orig-id")
        self.assertEqual(session.mode, "fast")
        self.assertEqual(session.messages[0].content, "stay intact")

        mem = session_store.deserialize_memory({
            "max_messages": "bad",
            "max_tokens": True,
            "summaries": "not-list",
            "messages": [{"role": "user", "token_count": "x", "importance": -5, "tool_calls": ["oops"]}],
        })
        self.assertEqual(mem.max_messages, 30)
        self.assertEqual(mem.max_tokens, 8000)
        self.assertEqual(mem.summaries, [])
        wh = session_store.deserialize_work_history({"files_created": 123, "commands_run": ["ok", 1]})
        self.assertEqual(wh.files_created, [])
        self.assertEqual(wh.commands_run, ["ok"])
        msg = session_store.deserialize_message({
            "role": "assistant",
            "tool_calls": ["bad", {"id": 123, "name": "read_file", "arguments": "nope"}],
            "usage": {"prompt_tokens": "bad", "completion_tokens": True, "cached_tokens": -2},
        })
        self.assertEqual(len(msg.tool_calls), 1)
        self.assertEqual(msg.tool_calls[0].arguments, {})
        self.assertEqual(msg.usage.prompt_tokens, 0)
        self.assertEqual(msg.usage.completion_tokens, 0)
        self.assertEqual(msg.usage.cached_tokens, 0)


class SessionStoreAtomicityTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sessions_dir = Path(tmp.name) / "sessions"
        self.root = Path(tmp.name) / "proj"
        self.root.mkdir()

    def test_atomic_save_failure_keeps_previous_file_and_cleans_tmp(self):
        with patch.object(session_store, "get_sessions_dir", return_value=self.sessions_dir):
            saved = session_store.save_session(
                "s1",
                {
                    "working_dir": str(self.root),
                    "mode": "fast",
                    "messages": [{"role": "user", "content": "first"}],
                },
            )
            self.assertEqual(list(self.sessions_dir.glob("*.tmp")), [])
            original = saved.read_text(encoding="utf-8")

            with patch("hydra_code.session_store.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    session_store.save_session(
                        "s1",
                        {
                            "working_dir": str(self.root),
                            "mode": "fast",
                            "messages": [{"role": "user", "content": "broken"}],
                        },
                    )

            self.assertEqual(saved.read_text(encoding="utf-8"), original)
            self.assertEqual(list(self.sessions_dir.glob("*.tmp")), [])

    def test_corrupted_session_is_reported_by_store_and_cli(self):
        self.sessions_dir.mkdir(parents=True)
        (self.sessions_dir / "bad.json").write_text("{broken", encoding="utf-8")
        (self.sessions_dir / "not_obj.json").write_text("[]", encoding="utf-8")
        buf = StringIO()
        test_console = Console(file=buf, force_terminal=False, color_system=None, width=160)
        with (
            patch.object(session_store, "get_sessions_dir", return_value=self.sessions_dir),
            patch.object(cli, "console", test_console),
        ):
            items, corrupted = session_store.list_sessions_with_report(working_dir=str(self.root))
            self.assertEqual(items, [])
            self.assertEqual(set(corrupted), {"bad.json", "not_obj.json"})

            cli.show_saved_sessions(self.root)
            out = buf.getvalue()
            self.assertIn("损坏的会话文件", out)
            self.assertIn("bad.json", out)
            self.assertIn("not_obj.json", out)

    def test_corrupted_utf8_and_bad_schema_files_do_not_break_valid_listing(self):
        self.sessions_dir.mkdir(parents=True)
        (self.sessions_dir / "utf8_bad.json").write_bytes(b"\xff\xfe\x00\x01")
        (self.sessions_dir / "msgs_int.json").write_text('{"messages": 1}', encoding="utf-8")
        (self.sessions_dir / "dir_int.json").write_text('{"working_dir": 123}', encoding="utf-8")
        (self.sessions_dir / "arr.json").write_text("[]", encoding="utf-8")
        valid_buf = StringIO()
        test_console = Console(file=valid_buf, force_terminal=False, color_system=None)
        with (
            patch.object(session_store, "get_sessions_dir", return_value=self.sessions_dir),
            patch.object(cli, "console", test_console),
        ):
            session_store.save_session(
                "good1",
                {
                    "working_dir": str(self.root),
                    "mode": "fast",
                    "messages": [{"role": "user", "content": "valid prompt"}],
                },
            )
            items, corrupted = session_store.list_sessions_with_report(working_dir=str(self.root))
            self.assertEqual([i["session_id"] for i in items], ["good1"])
            self.assertEqual(
                set(corrupted), {"utf8_bad.json", "msgs_int.json", "dir_int.json", "arr.json"}
            )
            cli.show_saved_sessions(self.root)
            out = valid_buf.getvalue()
            self.assertIn("good1", out)
            self.assertIn("损坏的会话文件", out)

    def test_resume_and_sessions_isolate_working_dir_unless_include_all(self):
        proj_a = self.root / "proj_a"
        proj_b = self.root / "proj_b"
        proj_a.mkdir()
        proj_b.mkdir()
        buf = StringIO()
        test_console = Console(file=buf, force_terminal=False, color_system=None, width=160)
        with (
            patch.object(session_store, "get_sessions_dir", return_value=self.sessions_dir),
            patch.object(cli, "console", test_console),
        ):
            session_store.save_session(
                "sess-a",
                {
                    "working_dir": str(proj_a),
                    "mode": "fast",
                    "messages": [{"role": "user", "content": "from A"}],
                },
            )
            session_store.save_session(
                "sess-empty",
                {
                    "working_dir": "",
                    "mode": "fast",
                    "messages": [{"role": "user", "content": "empty dir"}],
                },
            )
            self.assertIsNone(session_store.load_session("", working_dir=str(proj_b)))
            cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
            sess_b = ChatSession(cfg, str(proj_b), interactive=False)
            ok_b, msg_b = sess_b.load_from_store("")
            self.assertFalse(ok_b)
            self.assertIn("--all", msg_b)

            cli.show_saved_sessions(proj_b)
            out = buf.getvalue()
            self.assertNotIn("sess-a", out)
            self.assertNotIn("sess-empty", out)
            self.assertIn("/sessions --all", out)

            ok_all, msg_all = sess_b.load_from_store("sess-a", include_all=True)
            self.assertTrue(ok_all)
            self.assertNotEqual(sess_b.session_id, "sess-a")
            self.assertIn("sess-a", msg_all)
            sess_b.save_to_store()
            orig_a = session_store.load_session("sess-a", working_dir=str(proj_a))
            self.assertIsNotNone(orig_a)
            self.assertEqual(orig_a["working_dir"], str(proj_a.resolve()))

            buf.truncate(0)
            buf.seek(0)
            cli.show_saved_sessions(proj_b, include_all=True)
            out_all = buf.getvalue()
            self.assertIn("sess-a", out_all)
            self.assertIn("sess-empty", out_all)


class CompactAndSaveWarningTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    async def test_compact_preserves_head_goal_and_latest_message_when_over_limit(self):
        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
        client.chat_stream.return_value = Message(role=Role.ASSISTANT, content="摘要完成")
        session.coordinator.agents = {ModelRole.FAST: ModelAgent(ModelRole.FAST, "fast", client)}

        session.messages = [
            Message(role=Role.SYSTEM, content="sys"),
            Message(role=Role.USER, content="INITIAL_GOAL_001: 构建核心服务"),
        ]
        for i in range(25):
            session.messages.append(Message(role=Role.ASSISTANT, content=f"middle-{i} " + ("x" * 1800)))
        session.messages.append(Message(role=Role.USER, content="LATEST_DECISION_999: 仅修改 cli.py"))

        ok, _ = await session.compact_conversation()
        self.assertTrue(ok)
        sent_prompt = client.chat_stream.await_args.kwargs["messages"][1].content
        self.assertIn("INITIAL_GOAL_001", sent_prompt)
        self.assertIn("LATEST_DECISION_999", sent_prompt)
        self.assertIn("中间", sent_prompt)

    async def test_save_to_store_failure_warns_without_polluting_json_stdout(self):
        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        session.messages = [
            Message(role=Role.SYSTEM, content="sys"),
            Message(role=Role.USER, content="hello"),
        ]
        buf = StringIO()
        test_console = Console(file=buf, force_terminal=False, color_system=None, width=160)
        with (
            patch.object(chat_module, "console", test_console),
            patch.object(session_store, "save_session", side_effect=OSError("disk readonly")),
        ):
            self.assertIsNone(session.save_to_store())
        self.assertEqual(session.last_save_error, "disk readonly")
        self.assertIn("会话保存失败", buf.getvalue())

        client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
        client.chat_stream.return_value = Message(role=Role.ASSISTANT, content="ok reply")
        session2 = ChatSession(cfg, str(self.root), interactive=False)
        session2.coordinator.agents = {ModelRole.FAST: ModelAgent(ModelRole.FAST, "fast", client)}
        out = StringIO()
        with (
            patch.object(cli, "_create_session", return_value=session2),
            patch.object(session_store, "save_session", side_effect=OSError("disk readonly")),
            patch("sys.stdout", out),
        ):
            code = await cli._run_once(cfg, self.root, True, "hi", output_format="json")
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue().strip())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["response"], "ok reply")
        self.assertEqual(session2.last_save_error, "disk readonly")

    async def test_resume_clears_old_checkpoints_only_after_success(self):
        sessions_dir = self.root / "sessions"
        sessions_dir.mkdir()
        target = self.root / "old.txt"
        target.write_text("v0", encoding="utf-8")

        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        session.coordinator.tool_registry.begin_turn("old edit")
        paths = session.coordinator.tool_registry.checkpoints.capture_before(
            "write_file", {"file_path": str(target)}, str(self.root)
        )
        target.write_text("v1", encoding="utf-8")
        session.coordinator.tool_registry.checkpoints.mark_mutated(paths)
        self.assertEqual(session.coordinator.tool_registry.checkpoints.checkpoint_count, 1)

        with patch.object(session_store, "get_sessions_dir", return_value=sessions_dir):
            session_store.save_session(
                "other-sess",
                {
                    "working_dir": str(self.root),
                    "mode": "fast",
                    "messages": [{"role": "user", "content": "other"}],
                },
            )
            ok_miss, _ = session.load_from_store("missing-id")
            self.assertFalse(ok_miss)
            self.assertEqual(session.coordinator.tool_registry.checkpoints.checkpoint_count, 1)

            ok_load, _ = session.load_from_store("other-sess")
            self.assertTrue(ok_load)
        self.assertEqual(session.coordinator.tool_registry.checkpoints.checkpoint_count, 0)
        ok_undo, _ = session.coordinator.tool_registry.checkpoints.undo(1)
        self.assertFalse(ok_undo)
        self.assertEqual(target.read_text(encoding="utf-8"), "v1")

    async def test_compact_preserves_tail_of_single_long_user_message(self):
        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
        client.chat_stream.return_value = Message(role=Role.ASSISTANT, content="ok")
        session.coordinator.agents = {ModelRole.FAST: ModelAgent(ModelRole.FAST, "fast", client)}
        session.messages = [
            Message(role=Role.SYSTEM, content="sys"),
            Message(role=Role.USER, content=("a" * 2100) + " LATEST_DECISION_2100"),
            Message(role=Role.USER, content=("b" * 5000) + " LATEST_DECISION_5000"),
        ]

        ok, _ = await session.compact_conversation()
        self.assertTrue(ok)
        sent_prompt = client.chat_stream.await_args.kwargs["messages"][1].content
        self.assertIn("LATEST_DECISION_2100", sent_prompt)
        self.assertIn("LATEST_DECISION_5000", sent_prompt)
        self.assertIn("[用户消息头部]", sent_prompt)
        self.assertIn("[用户消息尾部]", sent_prompt)

        fallback_session = ChatSession(cfg, str(self.root), interactive=False)
        fallback_session.coordinator.agents = {}
        fallback_session.messages = [
            Message(role=Role.SYSTEM, content="sys"),
            Message(role=Role.USER, content=("c" * 3000) + " LATEST_FALLBACK_DECISION"),
            Message(role=Role.ASSISTANT, content="收到"),
        ]
        ok_fb, _ = await fallback_session.compact_conversation()
        self.assertTrue(ok_fb)
        self.assertIn("LATEST_FALLBACK_DECISION", fallback_session.messages[1].content)


class SymlinkBoundaryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        outer = TemporaryDirectory()
        self.addCleanup(outer.cleanup)
        self.outer = Path(outer.name).resolve()
        self.root = self.outer / "workspace"
        self.root.mkdir()
        self.outside_file = self.outer / "secret.py"
        self.outside_file.write_text("SECRET_TOKEN = 'xyz'\n", encoding="utf-8")
        self.sub = self.root / "pkg"
        self.sub.mkdir()
        self.leak_link = self.sub / "leak.py"
        self.leak_link.write_text("placeholder\n", encoding="utf-8")
        self.normal_file = self.sub / "ok.py"
        self.normal_file.write_text("NORMAL = 1\n", encoding="utf-8")

    def _mock_symlink_helpers(self):
        orig_is_symlink = Path.is_symlink
        orig_resolve = Path.resolve

        def fake_is_symlink(p: Path) -> bool:
            if p == self.leak_link:
                return True
            return orig_is_symlink(p)

        def fake_resolve(p: Path, strict: bool = False) -> Path:
            if p == self.leak_link:
                return self.outside_file
            return orig_resolve(p, strict=strict)

        return (
            patch.object(Path, "is_symlink", fake_is_symlink),
            patch.object(Path, "resolve", fake_resolve),
        )

    async def test_search_copy_context_and_mentions_block_escaping_symlink(self):
        p_sym, p_res = self._mock_symlink_helpers()
        with p_sym, p_res, patch("hydra_code.codebase.context.list_git_workspace_files", return_value=None):
            sf_res = await SearchFilesTool().execute({"pattern": "**/*.py", "path": "."}, str(self.root))
            self.assertTrue(sf_res.success)
            self.assertIn("ok.py", sf_res.output)
            self.assertNotIn("leak.py", sf_res.output)

            sc_res = await SearchCodebaseTool().execute({"pattern": "NORMAL|placeholder", "path": "."}, str(self.root))
            self.assertTrue(sc_res.success)
            self.assertIn("ok.py", sc_res.output)
            self.assertNotIn("leak.py", sc_res.output)

            cp_res = await CopyFileTool().execute(
                {"source": str(self.sub), "destination": str(self.root / "pkg_copy")},
                str(self.root),
            )
            self.assertFalse(cp_res.success)
            self.assertIn("symlink outside working directory", cp_res.error)
            self.assertFalse((self.root / "pkg_copy").exists())

            sc = ctx_module.SmartContext(self.root)
            sc.scan()
            scanned_paths = {f.path.replace("\\", "/") for f in sc.files}
            self.assertIn("pkg/ok.py", scanned_paths)
            self.assertNotIn("pkg/leak.py", scanned_paths)

            expanded, _ = expand_at_mentions("查看 @pkg", self.root)
            self.assertIn("ok.py", expanded)
            self.assertNotIn("leak.py", expanded)


class GitIgnoreAndScanTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_reincluded_parent_does_not_hide_children_without_a_file_rule(self):
        for rules, hidden in (
            ("*/\n!src/\n", False),
            ("src/\n!src/\n", False),
            ("/src/\n!/src/\n", False),
            ("src\n!src/\n", False),
            ("*\n!src/\n", True),
            ("*/\n!src/\n*.py\n", True),
        ):
            with self.subTest(rules=rules):
                (self.root / ".gitignore").write_text(rules, encoding="utf-8")
                matcher = GitIgnoreMatcher(self.root)
                self.assertFalse(matcher.is_ignored("src", is_dir=True))
                self.assertEqual(matcher.is_ignored("src/demo.py"), hidden)

    def test_nested_gitignore_negation_parent_rule_and_escaped_space(self):
        (self.root / ".git" / "info").mkdir(parents=True)
        (self.root / ".git" / "info" / "exclude").write_text("local_only.tmp\n", encoding="utf-8")
        (self.root / ".gitignore").write_text(
            "logs/*\n!logs/keep.py\nblocked/\n!blocked/nope.py\ntrail\\ \n",
            encoding="utf-8",
        )
        sub = self.root / "sub"
        sub.mkdir()
        (sub / ".gitignore").write_text("*.gen.py\n!keep.gen.py\n", encoding="utf-8")

        matcher = GitIgnoreMatcher(self.root)
        self.assertTrue(matcher.is_ignored("local_only.tmp"))
        self.assertTrue(matcher.is_ignored("logs/app.log"))
        self.assertFalse(matcher.is_ignored("logs/keep.py"))
        self.assertTrue(matcher.is_ignored("blocked/nope.py"))
        self.assertTrue(matcher.is_ignored("trail "))
        self.assertFalse(matcher.is_ignored("trail"))
        self.assertTrue(matcher.is_ignored("sub/a.gen.py"))
        self.assertFalse(matcher.is_ignored("sub/keep.gen.py"))
        self.assertFalse(matcher.is_ignored("top.gen.py"))

    def test_smart_context_prefers_git_ls_files_and_caps_fallback_walk(self):
        (self.root / ".git").mkdir()
        (self.root / "tracked.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "ignored.py").write_text("y = 2\n", encoding="utf-8")
        (self.root / "中文.py").write_text("z = 3\n", encoding="utf-8")
        fake_stdout = "tracked.py\0中文.py\0node_modules/pkg/index.js\0".encode("utf-8")
        proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_stdout, stderr=b"")

        with patch("hydra_code.codebase.ignore.subprocess.run", return_value=proc):
            listed = list_git_workspace_files(self.root)
            self.assertEqual(listed, ["tracked.py", "中文.py"])
            sc = ctx_module.SmartContext(self.root)
            sc.scan()
            names = {Path(f.path).name for f in sc.files}
            self.assertEqual(names, {"tracked.py", "中文.py"})

        many_dir = self.root / "many"
        many_dir.mkdir()
        for i in range(6):
            (many_dir / f"f{i}.py").write_text("pass\n", encoding="utf-8")
        with (
            patch("hydra_code.codebase.context.list_git_workspace_files", return_value=None),
            patch.object(ctx_module, "MAX_WALK_SCANNED_FILES", 3),
        ):
            sc_cap = ctx_module.SmartContext(many_dir)
            sc_cap.scan()
            self.assertEqual(len(sc_cap.files), 3)
