"""覆盖网络安全、高危命令、并发写边界、原子写入、回滚边界、空响应判定与 JSON CLI 纯净性的回归测试。"""

import asyncio
import json
import os
import socket
import sys
import zlib
from contextlib import asynccontextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import create_autospec, patch

import httpx

from hydra_code import cli, config as config_module, session_store
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.codebase.context import WorkHistory
from hydra_code.config import Config
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.leader import LeaderCollaborator
from hydra_code.orchestration.parallel import ModuleSpec, ParallelCollaborator, ParallelTask, TaskStatus
from hydra_code.orchestration.roles import ModelRole
from hydra_code.orchestration.utils import is_within_target_files
from hydra_code.tools import (
    FetchUrlTool,
    ReadFileTool,
    SearchFilesTool,
    ToolRegistry,
    WriteFileTool,
    EditFileTool,
    get_default_tools,
)
from hydra_code.tools.base import assess_tool_risk, extract_command_prefix
from hydra_code.tools.command_tools import RunCommandTool, _read_stream_bounded
from hydra_code.tools.network_tools import MAX_RESPONSE_BYTES


def reply(content=None, *calls):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls))


def make_agent(role, *responses):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = list(responses)
    return ModelAgent(role, role.value, client), client.chat_stream


class _RawResponse:
    def __init__(self, status_code=200, headers=None, chunks=(), url="https://93.184.216.34/p"):
        self.status_code = status_code
        self.headers = headers or {"content-type": "text/plain"}
        self._chunks = list(chunks)
        self.url = httpx.URL(url)
        self.encoding = "utf-8"

    def raise_for_status(self):
        return None

    async def aiter_raw(self):
        for ch in self._chunks:
            yield ch


class _CaptureAsyncClient:
    def __init__(self, responses, **init_kwargs):
        self._responses = list(responses)
        self.init_kwargs = init_kwargs
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    @asynccontextmanager
    async def stream(self, method, url, follow_redirects=False, headers=None, extensions=None):
        self.calls.append((method, url, follow_redirects, headers, extensions))
        yield self._responses.pop(0)


class FetchUrlHardeningTests(IsolatedAsyncioTestCase):
    async def test_pins_ip_disables_proxy_and_resolves_relative_redirect_against_origin(self):
        public_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        redir = _RawResponse(
            status_code=302,
            headers={"location": "/final"},
            url="https://93.184.216.34/start",
        )
        final = _RawResponse(
            status_code=200,
            headers={"content-type": "text/plain"},
            chunks=[b"pinned ok"],
            url="https://93.184.216.34/final",
        )
        holder = {}

        def factory(**kwargs):
            holder["client"] = _CaptureAsyncClient([redir, final], **kwargs)
            return holder["client"]

        with (
            patch("hydra_code.tools.network_tools.socket.getaddrinfo", return_value=public_info),
            patch("hydra_code.tools.network_tools.httpx.AsyncClient", side_effect=factory),
        ):
            res = await FetchUrlTool().execute({"url": "https://example.com/start"}, ".")

        self.assertTrue(res.success)
        self.assertIn("pinned ok", res.output)
        client = holder["client"]
        self.assertFalse(client.init_kwargs["trust_env"])
        self.assertEqual(client.init_kwargs["headers"]["Accept-Encoding"], "identity")
        self.assertEqual(client.calls[0][1], "https://93.184.216.34/start")
        self.assertEqual(client.calls[0][3]["Host"], "example.com")
        self.assertEqual(client.calls[0][4]["sni_hostname"], "example.com")
        self.assertEqual(client.calls[1][1], "https://93.184.216.34/final")
        self.assertEqual(client.calls[1][3]["Host"], "example.com")

    async def test_gzip_bomb_is_capped_and_unknown_encoding_blocked(self):
        public_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        comp = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        payload = comp.compress(b"A" * (MAX_RESPONSE_BYTES * 3)) + comp.flush()
        bomb_resp = _RawResponse(
            headers={"content-type": "text/plain", "content-encoding": "gzip"},
            chunks=[payload],
        )
        br_resp = _RawResponse(
            headers={"content-type": "text/plain", "content-encoding": "br"},
            chunks=[b"\x01\x02"],
        )

        with (
            patch("hydra_code.tools.network_tools.socket.getaddrinfo", return_value=public_info),
            patch("hydra_code.tools.network_tools.httpx.AsyncClient", return_value=_CaptureAsyncClient([bomb_resp])),
        ):
            res_bomb = await FetchUrlTool().execute({"url": "https://example.com/bomb", "raw": True}, ".")
        self.assertTrue(res_bomb.success)
        self.assertIn("2MB 上限", res_bomb.output)

        with (
            patch("hydra_code.tools.network_tools.socket.getaddrinfo", return_value=public_info),
            patch("hydra_code.tools.network_tools.httpx.AsyncClient", return_value=_CaptureAsyncClient([br_resp])),
        ):
            res_br = await FetchUrlTool().execute({"url": "https://example.com/br"}, ".")
        self.assertFalse(res_br.success)
        self.assertIn("content-encoding", res_br.error.lower())


class CommandAndSensitiveReadRiskTests(TestCase):
    def test_wrappers_git_global_opts_and_sensitive_files(self):
        self.assertEqual(extract_command_prefix("git -C repo status"), "")
        self.assertEqual(extract_command_prefix("sudo rm -rf /tmp/x"), "")
        self.assertEqual(extract_command_prefix("git status"), "git status")

        for cmd in (
            "git -C repo reset --hard",
            "git -c core.pager=cat clean --force -d",
            "sudo rm -rf /tmp/demo",
            "find . -delete",
            "find . -exec rm -rf {} +",
            "git clean --force",
        ):
            level, _ = assess_tool_risk("run_command", {"command": cmd}, ".")
            self.assertEqual(level, "high", f"expected high risk for: {cmd}")

        self.assertEqual(assess_tool_risk("read_file", {"file_path": ".env"}, ".")[0], "standard")
        self.assertEqual(assess_tool_risk("read_file", {"file_path": "keys/id_rsa"}, ".")[0], "standard")
        self.assertEqual(assess_tool_risk("read_file", {"file_path": ".env.example"}, ".")[0], "readonly")


class WriteScopeAndBatchIsolationTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"HYDRA_HOME": str(self.root / ".hydra-home")})
        env.start()
        self.addCleanup(env.stop)

    def test_traversal_and_non_readonly_command_blocked_and_undeclared_module_serialized(self):
        self.assertFalse(is_within_target_files("src/../secret.py", ["src"]))
        self.assertTrue(is_within_target_files("src/sub/a.py", ["src"]))

        registry = ToolRegistry(auto_approve=True)
        leader = LeaderCollaborator({}, registry, str(self.root))
        par = ParallelCollaborator({}, registry, str(self.root))

        bad_write = ToolCall("w", "write_file", {"file_path": "src/../secret.py", "content": "x"})
        bad_cmd = ToolCall("c", "run_command", {"command": "python -c \"open('secret.py','w')\""})
        ok_cmd = ToolCall("r", "run_command", {"command": "git status"})

        self.assertIsNotNone(leader._check_write_scope(bad_write, ["src"]))
        self.assertIsNotNone(par._check_write_scope(bad_write, ["src"]))
        self.assertIsNotNone(leader._check_write_scope(bad_cmd, ["src"]))
        self.assertIsNotNone(par._check_write_scope(bad_cmd, ["src"]))
        self.assertIsNone(leader._check_write_scope(ok_cmd, ["src"]))
        self.assertIsNone(par._check_write_scope(ok_cmd, ["src"]))

        modules = [
            ModuleSpec("m1", "d", "i", ModelRole.FAST, target_files=["a.py"]),
            ModuleSpec("m2", "d", "i", ModelRole.PRO, target_files=[]),
            ModuleSpec("m3", "d", "i", ModelRole.SONNET, target_files=["b.py"]),
        ]
        batches = ParallelCollaborator._split_conflicting_batches([["m1", "m2", "m3"]], modules)
        self.assertEqual(batches, [["m1", "m3"], ["m2"]])


class AtomicWriteUndoAndHistoryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"HYDRA_HOME": str(self.root / ".hydra-home")})
        env.start()
        self.addCleanup(env.stop)

    def _make_registry(self) -> ToolRegistry:
        registry = ToolRegistry(auto_approve=True)
        for tool in get_default_tools():
            registry.register(tool)
        return registry

    async def test_atomic_write_and_edit_do_not_truncate_on_encode_failure(self):
        target = self.root / "keep.txt"
        target.write_text("SAFE_CONTENT", encoding="utf-8")

        res_w = await WriteFileTool().execute(
            {"file_path": str(target), "content": "bad\ud800text"}, str(self.root)
        )
        self.assertFalse(res_w.success)
        self.assertEqual(target.read_text(encoding="utf-8"), "SAFE_CONTENT")

        res_e = await EditFileTool().execute(
            {"file_path": str(target), "old_content": "SAFE_CONTENT", "new_content": "bad\ud800"},
            str(self.root),
        )
        self.assertFalse(res_e.success)
        self.assertEqual(target.read_text(encoding="utf-8"), "SAFE_CONTENT")

    async def test_copy_overwrite_dir_conflict_large_move_and_create_dir_undo(self):
        registry = self._make_registry()

        src_file = self.root / "src.txt"
        src_file.write_text("NEW_VER", encoding="utf-8")
        dst_dir = self.root / "existing"
        dst_dir.mkdir()
        overwritten = dst_dir / "src.txt"
        overwritten.write_text("OLD_VER", encoding="utf-8")

        registry.begin_turn("copy overwrite")
        res_cp = await registry.execute(
            ToolCall("c1", "copy_file", {"source": str(src_file), "destination": str(dst_dir)}),
            str(self.root), role="fast",
        )
        self.assertTrue(res_cp.success)
        self.assertFalse(res_cp.metadata["created"])
        self.assertEqual(overwritten.read_text(encoding="utf-8"), "NEW_VER")
        ok_cp, _ = registry.checkpoints.undo(1)
        self.assertTrue(ok_cp)
        self.assertEqual(overwritten.read_text(encoding="utf-8"), "OLD_VER")

        small_dir = self.root / "mod_a"
        small_dir.mkdir()
        (small_dir / "item.txt").write_text("v0", encoding="utf-8")
        moved_dir = self.root / "mod_b"
        registry.begin_turn("move dir conflict")
        await registry.execute(
            ToolCall("m1", "move_file", {"source": str(small_dir), "destination": str(moved_dir)}),
            str(self.root), role="fast",
        )
        (moved_dir / "item.txt").write_text("external edit", encoding="utf-8")
        ok_conflict, logs_conflict = registry.checkpoints.undo(1)
        self.assertFalse(ok_conflict)
        self.assertIn("外部修改", "\n".join(logs_conflict))
        self.assertEqual((moved_dir / "item.txt").read_text(encoding="utf-8"), "external edit")
        registry.checkpoints.clear()

        big_src = self.root / "big_a"
        big_src.mkdir()
        for i in range(51):
            (big_src / f"f{i}.txt").write_text(f"data-{i}", encoding="utf-8")
        big_dst = self.root / "big_b"
        registry.begin_turn("move big")
        await registry.execute(
            ToolCall("m2", "move_file", {"source": str(big_src), "destination": str(big_dst)}),
            str(self.root), role="fast",
        )
        ok_big, _ = registry.checkpoints.undo(1)
        self.assertTrue(ok_big)
        self.assertFalse(big_dst.exists())
        self.assertEqual(len(list(big_src.glob("f*.txt"))), 51)
        self.assertEqual((big_src / "f50.txt").read_text(encoding="utf-8"), "data-50")

        nested_new = self.root / "new_p" / "new_c"
        registry.begin_turn("mkdir")
        await registry.execute(
            ToolCall("mk", "create_directory", {"directory_path": str(nested_new)}),
            str(self.root), role="fast",
        )
        self.assertTrue(nested_new.is_dir())
        ok_mk, _ = registry.checkpoints.undo(1)
        self.assertTrue(ok_mk)
        self.assertFalse((self.root / "new_p").exists())

    async def test_work_history_distinguishes_overwrite_and_tracks_deleted(self):
        existing = self.root / "exist.txt"
        existing.write_text("old", encoding="utf-8")
        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        fast, _ = make_agent(
            ModelRole.FAST,
            reply(
                None,
                ToolCall("r1", "read_file", {"file_path": str(existing)}),
                ToolCall("w1", "write_file", {"file_path": str(existing), "content": "new"}),
                ToolCall("d1", "delete_file", {"file_path": str(existing)}),
            ),
            reply("done"),
        )
        session.coordinator.agents = {ModelRole.FAST: fast}
        with redirect_stdout(StringIO()):
            await session.process_message("overwrite and delete")
        self.assertEqual(session.work_history.files_created, [])
        self.assertIn(str(existing), session.work_history.files_modified)
        self.assertIn(str(existing), session.work_history.files_deleted)

    async def test_long_single_line_read_and_search_file_cap(self):
        long_file = self.root / "long.txt"
        long_file.write_text("x" * 20000 + "\nsecond\n", encoding="utf-8")
        res_r = await ReadFileTool().execute({"file_path": str(long_file)}, str(self.root))
        self.assertTrue(res_r.success)
        self.assertIn("20000 字符", res_r.output)
        self.assertIn("second", res_r.output)

        many_dir = self.root / "many"
        many_dir.mkdir()
        for i in range(10):
            (many_dir / f"a{i}.txt").write_text("1", encoding="utf-8")
        with (
            patch("hydra_code.tools.file_tools.MAX_COLLECTED_FILE_MATCHES", 3),
            patch("hydra_code.tools.file_tools.MAX_COUNTED_FILE_MATCHES", 5),
        ):
            res_s = await SearchFilesTool().execute({"pattern": "*.txt", "path": str(many_dir)}, str(self.root))
        self.assertTrue(res_s.success)
        self.assertLessEqual(len(res_s.output.splitlines()), 10)


class EmptyAfterFailedToolAndSalvageTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"HYDRA_HOME": str(self.root / ".hydra-home")})
        env.start()
        self.addCleanup(env.stop)

    async def _run_json(self, mode, agents, prompt):
        cfg = Config(auto_approve=True, single_model_mode=(mode == "fast"), default_work_mode=mode)
        session = ChatSession(cfg, str(self.root), interactive=False)
        session.coordinator.agents = dict(agents)
        session.set_mode(mode)
        out = StringIO()
        with patch.object(cli, "_create_session", return_value=session), patch("sys.stdout", out):
            code = await cli._run_once(cfg, self.root, True, prompt, output_format="json")
        return code, json.loads(out.getvalue().strip())

    async def test_failed_tool_followed_by_empty_or_whitespace_reply_fails_every_mode(self):
        bad_call = ToolCall("bad", "edit_file", {"file_path": "nope.py", "old_content": "a", "new_content": "b"})

        fast_single, _ = make_agent(ModelRole.FAST, reply(None, bad_call), reply("   "))
        code, payload = await self._run_json("fast", {ModelRole.FAST: fast_single}, "edit")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])

        fast_auto, _ = make_agent(
            ModelRole.FAST,
            reply('{"complexity":"simple","strategy":"single"}'),
            reply(None, bad_call),
            reply("  \n "),
        )
        code, payload = await self._run_json("auto", {ModelRole.FAST: fast_auto}, "edit")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])

        fast_worker, _ = make_agent(ModelRole.FAST, reply(None, bad_call), reply("   "))
        registry = ToolRegistry(auto_approve=True)
        for tool in get_default_tools():
            registry.register(tool)
        leader = LeaderCollaborator({ModelRole.FAST: fast_worker}, registry, str(self.root))
        from hydra_code.orchestration.leader import SubTask
        leader.tasks["task_1"] = SubTask(id="task_1", description="edit", assigned_to=ModelRole.FAST)
        await leader._execute_worker_task("task_1")
        self.assertEqual(leader.tasks["task_1"].status, "failed")

        plan = {"modules": [{"name": "part", "role": "fast", "target_files": ["part.py"]}]}
        fast_fail, _ = make_agent(ModelRole.FAST, RuntimeError("boom"))
        opus_bad_rep, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("analysis"),
            reply(None, bad_call),
            reply("   "),
            reply("已整合完毕"),
        )
        code, payload = await self._run_json(
            "parallel", {ModelRole.FAST: fast_fail, ModelRole.OPUS: opus_bad_rep}, "build"
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("part", payload["error"])

    async def test_parallel_integration_unrelated_write_cannot_mask_failed_module(self):
        plan = {"modules": [{"name": "part", "role": "fast", "target_files": ["part.py"]}]}
        fast_fail, _ = make_agent(ModelRole.FAST, RuntimeError("worker crash"))
        opus_notes, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("analysis"),
            reply(None),
            reply(None, ToolCall("n1", "write_file", {"file_path": "notes.txt", "content": "unrelated"})),
            reply("写了 notes.txt，整合成功"),
        )
        code, payload = await self._run_json(
            "parallel", {ModelRole.FAST: fast_fail, ModelRole.OPUS: opus_notes}, "build"
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("part", payload["error"])

        fast_fail2, _ = make_agent(ModelRole.FAST, RuntimeError("worker crash"))
        opus_fix, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("analysis"),
            reply(None),
            reply(None, ToolCall("p1", "write_file", {"file_path": "part.py", "content": "x = 1\n"})),
            reply("已补写 part.py"),
        )
        code, payload = await self._run_json(
            "parallel", {ModelRole.FAST: fast_fail2, ModelRole.OPUS: opus_fix}, "build"
        )
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])


class JsonCliAndMiscHardeningTests(IsolatedAsyncioTestCase):
    async def test_json_cli_purity_and_nonzero_exit_for_startup_errors(self):
        out = StringIO()
        with (
            patch("sys.argv", ["hydra", "-y", "--output-format", "json", "hi"]),
            patch("sys.stdin", StringIO("")),
            patch("sys.stdout", out),
            patch.object(cli, "load_config_with_error", return_value=(Config(), None)),
        ):
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
        self.assertEqual(ctx.exception.code, 1)
        payload = json.loads(out.getvalue().strip())
        self.assertFalse(payload["ok"])
        self.assertIn("API", payload["error"])

        with TemporaryDirectory() as tmp:
            bad_cfg = Path(tmp) / ".hydra-code"
            bad_cfg.write_bytes(b"\xff\xfe\x00")
            with patch.object(config_module, "get_config_path", return_value=bad_cfg):
                _, err = config_module.load_config_with_error()
            self.assertIsNotNone(err)

            out_err = StringIO()
            with (
                patch("sys.argv", ["hydra", "--output-format", "json", "hi"]),
                patch("sys.stdin", StringIO("")),
                patch("sys.stdout", out_err),
                patch.object(cli, "load_config_with_error", return_value=(Config(), "配置损坏")),
            ):
                with self.assertRaises(SystemExit) as ctx2:
                    cli.main()
            self.assertEqual(ctx2.exception.code, 1)
            payload2 = json.loads(out_err.getvalue().strip())
            self.assertFalse(payload2["ok"])
            self.assertEqual(payload2["error"], "配置损坏")

            out_init = StringIO()
            with (
                patch.dict(os.environ, {"HYDRA_HOME": str(Path(tmp) / ".hydra-home")}),
                patch("sys.stdout", out_init),
                patch.object(cli, "_create_session", side_effect=RuntimeError("init boom")),
            ):
                code = await cli._run_once(Config(), Path(tmp), True, "hi", output_format="json")
            self.assertEqual(code, 1)
            payload3 = json.loads(out_init.getvalue().strip())
            self.assertFalse(payload3["ok"])
            self.assertIn("init boom", payload3["error"])

    async def test_bounded_stream_reader_and_session_case_sensitivity(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b"H" * 100 + b"M" * 500 + b"T" * 100)
        reader.feed_eof()
        data, dropped = await _read_stream_bounded(reader, head_bytes=50, tail_bytes=50)
        self.assertGreater(dropped, 0)
        self.assertTrue(data.startswith(b"H" * 50))
        self.assertTrue(data.endswith(b"T" * 50))

        with patch.object(session_store.sys, "platform", "linux"):
            self.assertNotEqual(
                session_store._norm_dir_key("/tmp/ProjA"),
                session_store._norm_dir_key("/tmp/proja"),
            )
