"""覆盖大文件移动回滚、非交互拒审、JSON 输出稳定性、edit_file 校验、Parallel 轮数上限、跨目录会话分叉与 --version 的回归测试。"""

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, create_autospec, patch

from hydra_code import __version__, cli, session_store
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.config import Config
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import EditFileTool, ToolRegistry, get_default_tools
from hydra_code.ui import console, ui


def reply(content=None, *calls):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls))


def make_agent(role, *responses):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = list(responses)
    return ModelAgent(role, role.value, client), client.chat_stream


class LargeFileMoveUndoTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = ToolRegistry(auto_approve=True)
        for tool in get_default_tools():
            self.registry.register(tool)

    def _make_large_file(self, name: str, byte_pattern: bytes = b"A") -> tuple[Path, bytes]:
        path = self.root / name
        data = byte_pattern * (2 * 1024 * 1024 + 128 * 1024)
        path.write_bytes(data)
        return path, data

    async def test_plain_undo_restores_large_single_file_move(self):
        src, expected = self._make_large_file("big_src.bin", b"X")
        dst = self.root / "big_dst.bin"
        self.registry.begin_turn("move large file")
        res = await self.registry.execute(
            ToolCall("m1", "move_file", {"source": str(src), "destination": str(dst)}),
            str(self.root), role="fast",
        )
        self.assertTrue(res.success)
        self.assertFalse(src.exists())
        self.assertTrue(dst.exists())

        ok, _ = self.registry.checkpoints.undo(1)
        self.assertTrue(ok)
        self.assertTrue(src.exists())
        self.assertFalse(dst.exists())
        self.assertEqual(src.read_bytes(), expected)
        self.assertEqual(self.registry.checkpoints.checkpoint_count, 0)

    async def test_large_file_move_undo_never_deletes_dst_when_src_recreated(self):
        src, expected = self._make_large_file("big_a.bin", b"Y")
        dst = self.root / "big_b.bin"
        self.registry.begin_turn("move large file")
        await self.registry.execute(
            ToolCall("m1", "move_file", {"source": str(src), "destination": str(dst)}),
            str(self.root), role="fast",
        )
        src.write_bytes(b"recreated")

        ok, _ = self.registry.checkpoints.undo(1, force=True)
        self.assertFalse(ok)
        self.assertTrue(dst.exists())
        self.assertEqual(dst.read_bytes(), expected)
        self.assertEqual(self.registry.checkpoints.checkpoint_count, 1)

    async def test_large_file_move_undo_detects_external_modification(self):
        src, _ = self._make_large_file("big_m.bin", b"Z")
        dst = self.root / "big_n.bin"
        self.registry.begin_turn("move large file")
        await self.registry.execute(
            ToolCall("m1", "move_file", {"source": str(src), "destination": str(dst)}),
            str(self.root), role="fast",
        )
        with open(dst, "ab") as f:
            f.write(b"external-edit")

        ok, logs = self.registry.checkpoints.undo(1)
        self.assertFalse(ok)
        self.assertIn("外部修改", "\n".join(logs))
        self.assertTrue(dst.exists())
        self.assertFalse(src.exists())

    async def test_chained_large_file_move_undo(self):
        src, expected = self._make_large_file("chain_a.bin", b"C")
        mid = self.root / "chain_b.bin"
        dst = self.root / "chain_c.bin"
        self.registry.begin_turn("chained move")
        r1 = await self.registry.execute(
            ToolCall("m1", "move_file", {"source": str(src), "destination": str(mid)}),
            str(self.root), role="fast",
        )
        r2 = await self.registry.execute(
            ToolCall("m2", "move_file", {"source": str(mid), "destination": str(dst)}),
            str(self.root), role="fast",
        )
        self.assertTrue(r1.success and r2.success)

        ok, _ = self.registry.checkpoints.undo(1)
        self.assertTrue(ok)
        self.assertTrue(src.exists())
        self.assertFalse(mid.exists())
        self.assertFalse(dst.exists())
        self.assertEqual(src.read_bytes(), expected)
        self.assertEqual(self.registry.checkpoints.checkpoint_count, 0)


class NonInteractiveApprovalTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    async def test_json_and_text_modes_deny_unapproved_tools_without_prompting(self):
        sample = self.root / "readme.txt"
        sample.write_text("hello", encoding="utf-8")
        for fmt in ("json", "text"):
            with self.subTest(output_format=fmt):
                target = self.root / f"blocked_{fmt}.txt"
                cfg = Config(auto_approve=False, single_model_mode=True, default_work_mode="fast")
                session = ChatSession(cfg, str(self.root), interactive=False)
                fast, stream = make_agent(
                    ModelRole.FAST,
                    reply(
                        None,
                        ToolCall("r1", "read_file", {"file_path": str(sample)}),
                        ToolCall("w1", "write_file", {"file_path": str(target), "content": "nope"}),
                        ToolCall("c1", "run_command", {"command": "echo hi"}),
                    ),
                    reply("已处理"),
                )
                session.coordinator.agents = {ModelRole.FAST: fast}
                out = StringIO()
                with (
                    patch.object(cli, "_create_session", return_value=session),
                    patch.object(ui, "confirm_tool", new=AsyncMock(return_value=True)) as confirm,
                    patch.object(console, "input", side_effect=AssertionError("should not read stdin")),
                    patch("sys.stdout", out),
                ):
                    code = await cli._run_once(cfg, self.root, None, "test", output_format=fmt)
                self.assertEqual(code, 0)
                confirm.assert_not_awaited()
                self.assertFalse(target.exists())
                tool_msgs = [
                    m for m in stream.await_args_list[1].kwargs["messages"] if m.role == Role.TOOL
                ]
                by_id = {m.tool_call_id: m.content for m in tool_msgs}
                self.assertIn("hello", by_id["r1"])
                self.assertIn("-y/--yes", by_id["w1"])
                self.assertIn("-y/--yes", by_id["c1"])
                if fmt == "json":
                    payload = json.loads(out.getvalue().strip())
                    self.assertTrue(payload["ok"])

    async def test_json_mode_allows_write_with_explicit_auto_approve(self):
        target = self.root / "allowed.txt"
        cfg = Config(auto_approve=False, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        session.auto_approve = True
        fast, _ = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("w1", "write_file", {"file_path": str(target), "content": "ok"})),
            reply("写入完成"),
        )
        session.coordinator.agents = {ModelRole.FAST: fast}
        out = StringIO()
        with patch.object(cli, "_create_session", return_value=session), patch("sys.stdout", out):
            code = await cli._run_once(cfg, self.root, True, "write", output_format="json")
        self.assertEqual(code, 0)
        self.assertTrue(target.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "ok")
        self.assertTrue(json.loads(out.getvalue().strip())["ok"])


class JsonCliAndVersionTests(TestCase):
    def test_argparse_error_outputs_json_with_exit_2(self):
        cases = (
            ["hydra", "--output-format", "json", "--max-turns", "bad", "任务"],
            ["hydra", "--output-format=json", "--max-turns", "bad", "任务"],
            ["hydra", "--output-format", "json", "--max-turns", "-1", "任务"],
        )
        for argv in cases:
            with self.subTest(argv=argv):
                out = StringIO()
                err = StringIO()
                with (
                    patch("sys.argv", argv),
                    patch("sys.stdin", StringIO("")),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        cli.main()
                self.assertEqual(ctx.exception.code, 2)
                self.assertEqual(err.getvalue(), "")
                payload = json.loads(out.getvalue().strip())
                self.assertFalse(payload["ok"])
                self.assertTrue(payload["error"])

    def test_json_stdout_utf8_on_gbk_wrapper(self):
        raw = io.BytesIO()
        gbk_stdout = io.TextIOWrapper(raw, encoding="gbk")
        payload = {"ok": True, "response": "完成 🐍✅", "error": None}
        with patch("sys.stdout", gbk_stdout):
            cli._write_json_stdout(payload)
        decoded = json.loads(raw.getvalue().decode("utf-8").strip())
        self.assertEqual(decoded, payload)

    def test_version_flags(self):
        for flag in ("--version", "-V"):
            with self.subTest(flag=flag):
                out = StringIO()
                with patch("sys.argv", ["hydra", flag]), redirect_stdout(out):
                    with self.assertRaises(SystemExit) as ctx:
                        cli.main()
                self.assertEqual(ctx.exception.code, 0)
                self.assertIn(f"hydra-code {__version__}", out.getvalue())


class EditFileValidationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "sample.txt"
        self.target.write_text("foo bar foo", encoding="utf-8")
        self.tool = EditFileTool()

    async def test_invalid_parameters_rejected_without_touching_file(self):
        bad_args_list = [
            {"file_path": str(self.target), "old_content": "foo"},
            {"file_path": str(self.target), "old_content": "foo", "new_content": None},
            {"file_path": str(self.target), "old_content": "foo", "new_content": 123},
            {"file_path": str(self.target), "old_content": "foo", "new_content": "baz", "replace_all": "false"},
            {"file_path": str(self.target), "old_content": "foo", "new_content": "baz", "replace_all": 1},
            {"file_path": str(self.target), "old_content": 123, "new_content": "baz"},
            {"file_path": 123, "old_content": "foo", "new_content": "baz"},
        ]
        for args in bad_args_list:
            with self.subTest(args=args):
                res = await self.tool.execute(args, str(self.root))
                self.assertFalse(res.success)
                self.assertEqual(self.target.read_text(encoding="utf-8"), "foo bar foo")

    async def test_explicit_empty_new_content_and_bool_replace_all(self):
        res_del = await self.tool.execute(
            {"file_path": str(self.target), "old_content": " bar", "new_content": ""},
            str(self.root),
        )
        self.assertTrue(res_del.success)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "foo foo")

        res_all = await self.tool.execute(
            {"file_path": str(self.target), "old_content": "foo", "new_content": "qux", "replace_all": True},
            str(self.root),
        )
        self.assertTrue(res_all.success)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "qux qux")


class ParallelMaxTurnsTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    async def test_direct_parallel_and_auto_parallel_respect_max_turns_1(self):
        plan = json.dumps({
            "modules": [{"name": "m1", "role": "fast", "target_files": ["m1.py"]}],
            "execution_order": [["m1"]],
        })
        ls_call = ToolCall("ls1", "list_directory", {"directory_path": str(self.root)})

        cfg = Config(auto_approve=True, default_work_mode="parallel", max_turns=1)
        direct_session = ChatSession(cfg, str(self.root), max_turns=1, interactive=False)
        fast_direct, fast_direct_stream = make_agent(ModelRole.FAST, reply(None, ls_call))
        opus_direct, opus_direct_stream = make_agent(
            ModelRole.OPUS,
            reply(plan),
            reply("analysis"),
            reply(None, ls_call),
            reply(None, ls_call),
        )
        direct_session.set_mode("parallel")
        direct_session.coordinator.agents = {
            ModelRole.FAST: fast_direct,
            ModelRole.OPUS: opus_direct,
        }
        with redirect_stdout(StringIO()):
            await direct_session.process_message("搭建多模块")
        self.assertEqual(fast_direct_stream.await_count, 1)
        self.assertEqual(opus_direct_stream.await_count, 4)

        auto_cfg = Config(auto_approve=True, default_work_mode="auto", max_turns=1)
        auto_session = ChatSession(auto_cfg, str(self.root), max_turns=1, interactive=False)
        fast_auto, fast_auto_stream = make_agent(
            ModelRole.FAST,
            reply('{"complexity":"complex","domain":"coding","intent":"new","strategy":"parallel","reason":"multi"}'),
            reply(None, ls_call),
        )
        opus_auto, opus_auto_stream = make_agent(
            ModelRole.OPUS,
            reply(plan),
            reply("analysis"),
            reply(None, ls_call),
            reply(None, ls_call),
        )
        auto_session.set_mode("auto")
        auto_session.coordinator.agents = {
            ModelRole.FAST: fast_auto,
            ModelRole.OPUS: opus_auto,
        }
        with redirect_stdout(StringIO()):
            await auto_session.process_message("搭建多模块")
        self.assertEqual(fast_auto_stream.await_count, 2)
        self.assertEqual(opus_auto_stream.await_count, 4)


class CrossDirResumeTests(TestCase):
    def test_cross_dir_resume_forks_session_and_preserves_original(self):
        with TemporaryDirectory() as root:
            home = Path(root) / "home"
            proj_a = Path(root) / "proj_a"
            proj_b = Path(root) / "proj_b"
            home.mkdir()
            proj_a.mkdir()
            proj_b.mkdir()
            with patch.object(Path, "home", return_value=home):
                session_store.save_session(
                    "sess-a",
                    {
                        "working_dir": str(proj_a),
                        "mode": "fast",
                        "messages": [{"role": "user", "content": "from project A"}],
                    },
                )
                cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")

                sess_b = ChatSession(cfg, str(proj_b), interactive=False)
                ok_b, msg_b = sess_b.load_from_store("sess-a", include_all=True)
                self.assertTrue(ok_b)
                self.assertNotEqual(sess_b.session_id, "sess-a")
                self.assertIn("sess-a", msg_b)
                sess_b.messages.append(Message(Role.USER, "follow-up in B"))
                sess_b.save_to_store()

                orig_a = session_store.load_session("sess-a", working_dir=str(proj_a))
                self.assertIsNotNone(orig_a)
                self.assertEqual(orig_a["working_dir"], str(proj_a.resolve()))
                self.assertEqual(len(orig_a["messages"]), 1)
                self.assertEqual(orig_a["messages"][0]["content"], "from project A")

                copied_b = session_store.load_session(sess_b.session_id, working_dir=str(proj_b))
                self.assertIsNotNone(copied_b)
                self.assertEqual(copied_b["working_dir"], str(proj_b.resolve()))
                self.assertEqual(len(copied_b["messages"]), 2)

                sess_a = ChatSession(cfg, str(proj_a), interactive=False)
                ok_a, _ = sess_a.load_from_store("sess-a")
                self.assertTrue(ok_a)
                self.assertEqual(sess_a.session_id, "sess-a")
