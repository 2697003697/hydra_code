"""P1 审计缺陷（#11–#25）离线回归测试。"""

import asyncio
import base64
import json
import os
import socket
import sys
import threading
import time
import zlib
from contextlib import asynccontextmanager, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch

import yaml
from fastapi.testclient import TestClient

from hydra_code import cli, session_store
from hydra_code.chat import ChatSession
from hydra_code.clients.base import Message, Role, ToolCall
from hydra_code.clients.openai_compatible import OpenAICompatibleClient
from hydra_code.codebase.ignore import GitIgnoreMatcher
from hydra_code.config import Config, ModelProfile, RoleConfig, parse_config
from hydra_code.credentials import credential_store
from hydra_code.memory import ConversationMemory, MemoryMessage, MessageType, _get_encoder, count_tokens
from hydra_code.orchestration.coordinator import DynamicCoordinator
from hydra_code.orchestration.leader import LeaderCollaborator
from hydra_code.orchestration.parallel import ModuleSpec, ParallelCollaborator, ParallelTask, TaskStatus
from hydra_code.orchestration.roles import ModelRole
from hydra_code.orchestration.state import CollaborationState
from hydra_code.orchestration.utils import guard_messages_for_window
from hydra_code.reasoning import (
    ReasoningProfile,
    normalize_reasoning_effort,
    parse_cli_think_spec,
    parse_reasoning_value,
    resolve_reasoning_injection,
    validate_reasoning_field,
)
from hydra_code.tools import SearchCodebaseTool, SearchFilesTool, ToolRegistry, get_default_tools
from hydra_code.tools.base import assess_tool_risk, extract_command_prefix
from hydra_code.tools.command_guard import is_readonly_command
from hydra_code.tools.command_tools import BackgroundJob, BackgroundJobManager, RunCommandTool, _decode_bounded_output
from hydra_code.tools.network_tools import (
    FetchUrlTool,
    _build_pinned_request,
    _read_bounded_body,
    _resolve_and_check_host,
    extract_text_from_html,
)
from hydra_code.web.server import create_app

from tests.test_mode_stability import make_agent, reply


class _RawStreamResp:
    def __init__(self, headers=None, chunks=()):
        self.headers = headers or {}
        self._chunks = list(chunks)

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk


class ReasoningAndYamlP1Tests(TestCase):
    def test_custom_top_level_fields_route_to_extra_body_and_protected_keys_rejected(self):
        for bad in ("timeout", "extra_headers", "extra_query"):
            with self.assertRaises(ValueError):
                validate_reasoning_field(bad, required=True)

        top, extra, meta = resolve_reasoning_injection(
            ReasoningProfile(preset="custom", field="thinking", values={"high": {"type": "enabled"}}),
            "high",
            provider="openai",
            base_url="https://api.example/v1",
            model_name="m1",
        )
        self.assertEqual(top, {})
        self.assertEqual(extra, {"thinking": {"type": "enabled"}})
        self.assertEqual(meta["extra_keys"], ["thinking"])

        top2, extra2, _ = resolve_reasoning_injection(
            ReasoningProfile(preset="custom", field="reasoning.effort", values={"max": "xhigh"}),
            "max",
            provider="openai",
            base_url="https://api.example/v1",
            model_name="m1",
        )
        self.assertEqual(top2, {})
        self.assertEqual(extra2, {"reasoning": {"effort": "xhigh"}})

        top3, extra3, _ = resolve_reasoning_injection(
            ReasoningProfile(preset="custom", field="enable_thinking", values={"high": True}),
            "high",
            provider="openai",
            base_url="https://api.example/v1",
            model_name="m1",
        )
        self.assertEqual(top3, {})
        self.assertEqual(extra3, {"enable_thinking": True})

    def test_yaml_unquoted_off_parsed_as_off_string(self):
        raw = yaml.safe_load(
            """
default_reasoning_effort: off
models:
  m1:
    provider: openai
    model_name: demo
    reasoning_effort: off
    reasoning_values:
      off: false
roles:
  fast:
    use_model: m1
    reasoning_effort: off
    reasoning_values:
      off: false
"""
        )
        cfg = parse_config(raw)
        self.assertEqual(cfg.default_reasoning_effort, "off")
        self.assertEqual(cfg.models["m1"].reasoning_effort, "off")
        self.assertEqual(cfg.models["m1"].reasoning_values, {"off": False})
        self.assertEqual(cfg.role_configs["fast"].reasoning_effort, "off")
        self.assertEqual(cfg.role_configs["fast"].reasoning_values, {"off": False})
        with self.assertRaises(ValueError):
            normalize_reasoning_effort(False, strict=True)

    def test_non_finite_values_rejected_and_nested_cli_think_spec(self):
        with self.assertRaises(ValueError):
            parse_reasoning_value(float("nan"))
        with self.assertRaises(ValueError):
            parse_reasoning_value({"budget": float("inf")})
        with self.assertRaises(ValueError):
            normalize_reasoning_effort(float("inf"), strict=True)
        self.assertEqual(parse_reasoning_value("NaN"), "NaN")
        with self.assertRaises(ValueError):
            parse_cli_think_spec('{"budget": NaN}', ("fast", "opus"))

        has_g, g_val, roles = parse_cli_think_spec(
            'medium,opus={"type":"enabled","budget_tokens":8192},fast=off',
            ("fast", "pro", "sonnet", "opus"),
        )
        self.assertTrue(has_g)
        self.assertEqual(g_val, "medium")
        self.assertEqual(roles["opus"], '{"type":"enabled","budget_tokens":8192}')
        self.assertEqual(roles["fast"], "off")


class OpenAIClientP1Tests(IsolatedAsyncioTestCase):
    async def _fake_stream(self):
        delta = SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None)
        yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

    async def test_max_retries_zero_and_400_fallback_guards(self):
        with patch("hydra_code.clients.openai_compatible.AsyncOpenAI") as mock_oai, patch(
            "hydra_code.clients.openai_compatible.AsyncAzureOpenAI"
        ) as mock_azure:
            OpenAICompatibleClient("k", "https://api.example/v1", "m", provider="openai")
            OpenAICompatibleClient("k", "https://my.openai.azure.com", "m", provider="azure")
            self.assertEqual(mock_oai.call_args.kwargs["max_retries"], 0)
            self.assertEqual(mock_azure.call_args.kwargs["max_retries"], 0)

        client = OpenAICompatibleClient(
            "k",
            "https://dashscope.example/v1",
            "qwen-plus",
            provider="openai",
            reasoning_profile=ReasoningProfile(preset="enable_thinking"),
            reasoning_effort="off",
        )
        client.retry_delays = (0.0,)
        client._client = MagicMock()
        client._client.chat.completions.create = AsyncMock(
            side_effect=[
                Exception("400 unknown parameter: enable_thinking"),
                self._fake_stream(),
            ]
        )
        await client.chat_stream([Message(Role.USER, "hi")])
        self.assertTrue(client._supports_enable_thinking)
        self.assertFalse(client._reasoning_disabled)

        client2 = OpenAICompatibleClient(
            "k",
            "https://api.openai.com/v1",
            "gpt-5",
            provider="openai",
            reasoning_profile=ReasoningProfile(preset="reasoning_effort"),
            reasoning_effort="max",
        )
        client2.retry_delays = (0.0,)
        client2._client = MagicMock()
        client2._client.chat.completions.create = AsyncMock(
            side_effect=Exception("400 invalid max_tokens value")
        )
        with self.assertRaises(Exception):
            await client2.chat_stream([Message(Role.USER, "hi")])
        self.assertNotIn("max", client2._downgraded_high_efforts)

        client2._reasoning_disabled = True
        client2._supports_enable_thinking = False
        client2._downgraded_high_efforts.add("xhigh")
        client2.set_reasoning_effort("high")
        self.assertFalse(client2._reasoning_disabled)
        self.assertTrue(client2._supports_enable_thinking)
        self.assertEqual(client2._downgraded_high_efforts, set())


class WebServerP1Tests(IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.home_dir = Path(self._tmp.name) / "home"
        self.work_dir = Path(self._tmp.name) / "work"
        self.alt_dir = Path(self._tmp.name) / "alt"
        self.home_dir.mkdir()
        self.work_dir.mkdir()
        self.alt_dir.mkdir()
        self._env_patch = patch.object(os, "environ", os.environ | {"HYDRA_HOME": str(self.home_dir)})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_update_model_cleans_orphaned_secret_on_switch_to_env(self):
        cfg = Config(
            models={
                "m1": ModelProfile(
                    name="m1",
                    provider="openai",
                    api_key_ref="dpapi:old_ref",
                    base_url="https://api.example/v1",
                    model_name="demo",
                )
            }
        )
        app = create_app(config=cfg, working_dir=self.work_dir, bootstrap_token="tok-sec")
        client = TestClient(app, base_url="http://127.0.0.1:8765")
        auth = client.post("/api/auth/bootstrap", json={"token": "tok-sec"})
        client.headers["Authorization"] = f"Bearer {auth.json()['session_token']}"
        with patch.object(credential_store, "delete_secret") as mock_del:
            resp = client.put("/api/models/m1", json={"api_key_ref": "env:DEMO_KEY"})
        self.assertEqual(resp.status_code, 200)
        mock_del.assert_called_once_with("dpapi:old_ref")

    def test_compact_and_browse_respect_turn_lock(self):
        app = create_app(config=Config(), working_dir=self.work_dir, bootstrap_token="tok-lock")
        state = app.state.workbench

        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            auth = client.post("/api/auth/bootstrap", json={"token": "tok-lock"})
            client.headers["Authorization"] = f"Bearer {auth.json()['session_token']}"
            compact_started = threading.Event()
            release_compact = threading.Event()

            async def slow_compact(_focus=""):
                compact_started.set()
                await asyncio.to_thread(release_compact.wait, 5.0)
                return True, "ok"

            compact_result: list = []

            def run_compact():
                compact_result.append(client.post("/api/compact", json={}))

            with patch.object(state.session, "compact_conversation", side_effect=slow_compact):
                t_compact = threading.Thread(target=run_compact)
                t_compact.start()
                self.assertTrue(compact_started.wait(5.0))
                r_conflict = client.post("/api/compact", json={})
                self.assertEqual(r_conflict.status_code, 409)
                release_compact.set()
                t_compact.join(timeout=5.0)
                self.assertEqual(compact_result[0].status_code, 200)

            picker_entered = threading.Event()
            resume_picker = threading.Event()

            async def fake_pick(_cwd):
                picker_entered.set()
                await asyncio.to_thread(resume_picker.wait, 5.0)
                return "selected", str(self.alt_dir)

            compact_hold_started = threading.Event()
            release_hold = threading.Event()

            async def hold_compact(_focus=""):
                compact_hold_started.set()
                await asyncio.to_thread(release_hold.wait, 5.0)
                return True, "ok"

            browse_result: list = []

            def run_browse():
                browse_result.append(client.post("/api/workspace/browse", json={"apply": True}))

            with (
                patch("hydra_code.web.server._pick_directory_dialog", side_effect=fake_pick),
                patch.object(state.session, "compact_conversation", side_effect=hold_compact),
            ):
                t_browse = threading.Thread(target=run_browse)
                t_browse.start()
                self.assertTrue(picker_entered.wait(5.0))
                t_hold = threading.Thread(target=lambda: client.post("/api/compact", json={}))
                t_hold.start()
                self.assertTrue(compact_hold_started.wait(5.0))
                resume_picker.set()
                t_browse.join(timeout=5.0)
                release_hold.set()
                t_hold.join(timeout=5.0)

            self.assertEqual(browse_result[0].status_code, 409)
            self.assertEqual(state.working_dir, self.work_dir.resolve())

    def test_ws_cancel_while_waiting_lock_and_sender_handles_non_serializable(self):
        app = create_app(config=Config(), working_dir=self.work_dir, bootstrap_token="tok-ws")
        state = app.state.workbench
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            auth = client.post("/api/auth/bootstrap", json={"token": "tok-ws"})
            client.headers["Authorization"] = f"Bearer {auth.json()['session_token']}"
            ticket = client.post("/api/auth/ws-ticket").json()["ticket"]
            with client.websocket_connect(
                f"/ws/session?ticket={ticket}",
                headers={
                    "host": "127.0.0.1:8765",
                    "origin": "http://127.0.0.1:8765",
                },
            ) as ws:
                connected = ws.receive_json()
                self.assertEqual(connected["type"], "connected")
                for ad in list(state._ws_adapters):
                    ad.emit({"type": "custom", "payload": object()})
                custom = ws.receive_json()
                self.assertEqual(custom["type"], "custom")
                self.assertIsInstance(custom["payload"], str)

                block_ev = threading.Event()

                async def slow_process(_msg):
                    await asyncio.to_thread(block_ev.wait, 5.0)

                with patch.object(state.session, "process_message", side_effect=slow_process):
                    ws.send_json({"type": "user_message", "content": "hi"})
                    ev_start = ws.receive_json()
                    self.assertEqual(ev_start["type"], "turn_start")
                    ws.send_json({"type": "cancel"})
                    seen = set()
                    for _ in range(5):
                        ev = ws.receive_json()
                        seen.add(ev["type"])
                        if "turn_complete" in seen:
                            break
                    block_ev.set()
                    self.assertIn("cancelled", seen)
                    self.assertIn("turn_complete", seen)


class VerifyAfterEditP1Tests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    async def test_no_consecutive_assistant_messages_and_failed_cmd_clears_flag(self):
        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
        session = ChatSession(cfg, str(self.root), interactive=False)
        fast, stream = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("w1", "write_file", {"file_path": "a.py", "content": "x=1\n"})),
            reply("已写好。"),
            reply("已补充说明。"),
        )
        session.coordinator.agents = {ModelRole.FAST: fast}
        with redirect_stdout(StringIO()):
            await session.process_message("写 a.py")
        roles = [m.role for m in session.messages]
        for i in range(len(roles) - 1):
            self.assertFalse(roles[i] == Role.ASSISTANT and roles[i + 1] == Role.ASSISTANT)
        self.assertEqual(stream.await_args_list[2].kwargs["messages"][-2].role, Role.ASSISTANT)
        self.assertEqual(stream.await_args_list[2].kwargs["messages"][-1].role, Role.USER)

        s_fail_cmd = ChatSession(cfg, str(self.root), interactive=False)
        fast2, stream2 = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("w2", "write_file", {"file_path": "b.py", "content": "x=1\n"})),
            reply(None, ToolCall("rc", "run_command", {"command": f'"{sys.executable}" -c "import sys; sys.exit(1)"'})),
            reply("测试失败已汇报。"),
        )
        s_fail_cmd.coordinator.agents = {ModelRole.FAST: fast2}
        with redirect_stdout(StringIO()):
            await s_fail_cmd.process_message("写 b.py 并运行失败命令")
        self.assertEqual(stream2.await_count, 3)

        coord = DynamicCoordinator(Config(auto_approve=True), str(self.root), interactive=False)
        fast3, stream3 = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("w3", "write_file", {"file_path": "c.py", "content": "x=1\n"})),
            reply("完成"),
            reply("已说明"),
        )
        coord.agents = {ModelRole.FAST: fast3}
        with redirect_stdout(StringIO()):
            await coord._quick_response("写 c.py")
        self.assertEqual(stream3.await_count, 3)
        req_msgs = stream3.await_args_list[2].kwargs["messages"]
        self.assertEqual(req_msgs[-2].role, Role.ASSISTANT)
        self.assertEqual(req_msgs[-1].role, Role.USER)


class SensitiveFilesAndCommandGuardP1Tests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    async def test_sensitive_file_bypasses_blocked_and_command_prefixes_narrowed(self):
        env_file = self.root / ".env"
        env_file.write_text("SECRET_TOKEN=supersecret\n", encoding="utf-8")
        normal_file = self.root / "app.py"
        normal_file.write_text("value = 1\n", encoding="utf-8")

        self.assertEqual(assess_tool_risk("read_file", {"file_path": "id_rsa."}, str(self.root))[0], "standard")
        self.assertEqual(assess_tool_risk("search_code", {"pattern": "SECRET", "path": ".env"}, str(self.root))[0], "standard")
        self.assertEqual(assess_tool_risk("copy_file", {"source": ".env", "destination": "leak.txt"}, str(self.root))[0], "standard")

        link = self.root / "alias.txt"
        try:
            link.symlink_to(env_file)
            self.assertEqual(assess_tool_risk("read_file", {"file_path": "alias.txt"}, str(self.root))[0], "standard")
        except OSError:
            pass

        registry = ToolRegistry(auto_approve=False, interactive=True)
        registry.permission_mode = "auto"
        self.assertTrue(registry._needs_approval("copy_file", "standard", {"source": ".env", "destination": "x.txt"}, str(self.root)))
        self.assertFalse(registry._needs_approval("copy_file", "standard", {"source": "app.py", "destination": "x.py"}, str(self.root)))

        with patch("hydra_code.tools.codebase_tools._find_trusted_rg", return_value=None):
            res = await SearchCodebaseTool().execute({"pattern": "SECRET_TOKEN", "path": "."}, str(self.root))
        self.assertTrue(res.success)
        self.assertNotIn("supersecret", res.output)

        self.assertFalse(is_readonly_command("git diff --no-index a.py b.py"))
        self.assertFalse(is_readonly_command("git show HEAD:.env"))
        self.assertFalse(is_readonly_command("hostname evil-host"))
        self.assertTrue(is_readonly_command("hostname"))
        self.assertEqual(extract_command_prefix("python script.py"), "")
        self.assertEqual(extract_command_prefix("node app.js"), "")
        self.assertEqual(extract_command_prefix("python -m pytest tests"), "python -m pytest")


class NetworkToolsP1Tests(IsolatedAsyncioTestCase):
    async def test_deflate_is_independent_of_chunk_boundaries(self):
        payload = b"hello raw deflate" * 20
        for wbits in (-zlib.MAX_WBITS, zlib.MAX_WBITS):
            compressor = zlib.compressobj(wbits=wbits)
            data = compressor.compress(payload) + compressor.flush()
            headers = {"content-encoding": "deflate"}
            for i in range(len(data) + 1):
                with self.subTest(wbits=wbits, split=i):
                    response = _RawStreamResp(headers, [data[:i], data[i:]])
                    self.assertEqual(await _read_bounded_body(response, len(payload)), (payload, False))
            single_bytes = [data[i:i + 1] for i in range(len(data))]
            for limit in (len(payload), len(payload) - 1):
                response = _RawStreamResp(headers, single_bytes)
                self.assertEqual(
                    await _read_bounded_body(response, limit), (payload[:limit], limit < len(payload))
                )

    async def test_pinned_host_idna_timeout_encoding_exact_cap_and_html(self):
        pinned_url, headers, exts = _build_pinned_request("https://user:pass@example.com:8443/path", "93.184.216.34")
        self.assertNotIn("user", headers["Host"])
        self.assertNotIn("pass", headers["Host"])
        self.assertEqual(headers["Host"], "example.com:8443")
        self.assertEqual(headers["Connection"], "close")
        self.assertEqual(exts["sni_hostname"], "example.com")
        self.assertEqual(pinned_url, "https://93.184.216.34:8443/path")

        def _raise_timeout(coro, **_kw):
            coro.close()
            raise asyncio.TimeoutError()

        with patch("hydra_code.tools.network_tools.asyncio.wait_for", side_effect=_raise_timeout):
            self.assertIsNone(await _resolve_and_check_host("slow.example", 443, timeout=1.0))

        gz = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        gz_data = gz.compress(b"hello gzip") + gz.flush()
        body_gz, trunc_gz = await _read_bounded_body(_RawStreamResp({"content-encoding": "x-gzip"}, [gz_data]), 1024)
        self.assertEqual(body_gz, b"hello gzip")
        self.assertFalse(trunc_gz)

        raw_def = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
        def_data = raw_def.compress(b"hello raw deflate") + raw_def.flush()
        body_def, trunc_def = await _read_bounded_body(_RawStreamResp({"content-encoding": "deflate"}, [def_data]), 1024)
        self.assertEqual(body_def, b"hello raw deflate")
        self.assertFalse(trunc_def)

        exact_body, exact_trunc = await _read_bounded_body(_RawStreamResp({}, [b"12345"]), 5)
        self.assertEqual(exact_body, b"12345")
        self.assertFalse(exact_trunc)

        over_body, over_trunc = await _read_bounded_body(_RawStreamResp({}, [b"12345", b"6"]), 5)
        self.assertEqual(over_body, b"12345")
        self.assertTrue(over_trunc)

        evil_html = "<script>" * 2000 + "hidden" + "<p>visible text</p>"
        t0 = time.perf_counter()
        extracted = extract_text_from_html(evil_html)
        self.assertLess(time.perf_counter() - t0, 0.5)
        self.assertEqual(extracted, "")
        self.assertIn("visible text", extract_text_from_html("<nav>menu</nav><p>visible text</p>"))


class CommandAndCodebaseP1Tests(IsolatedAsyncioTestCase):
    async def test_background_output_keeps_pending_bytes_on_fallback_and_eof(self):
        raw = "中文测试".encode("gbk")
        cases = [([raw[:i], raw[i:]], "中文测试") for i in range(1, len(raw))]
        cases += [([raw[i:i+1] for i in range(len(raw))], "中文测试"), ([b"ok\xd6"], "ok\ufffd")]
        with patch("hydra_code.tools.command_tools.locale.getpreferredencoding", return_value="gbk"):
            for chunks, expected in cases:
                with self.subTest(chunks=chunks):
                    proc = SimpleNamespace(
                        stdout=SimpleNamespace(read=AsyncMock(side_effect=[*chunks, b""])),
                        wait=AsyncMock(return_value=0), returncode=0,
                    )
                    job = BackgroundJob("j", "echo", ".", proc, None)
                    await BackgroundJobManager()._drain_job(job)
                    self.assertEqual(job.buffer, expected)
                    self.assertEqual(job.total_chars, len(expected))
                    proc.wait.assert_awaited_once()

    async def test_job_starting_during_reset_cannot_register_in_new_session(self):
        manager = BackgroundJobManager()
        proc = SimpleNamespace(stdout=None, wait=AsyncMock(return_value=0), returncode=None)

        async def spawn(*args, **kwargs):
            await manager.cleanup_all(manager.detach_jobs())
            return proc

        with (
            patch("hydra_code.tools.command_tools.asyncio.create_subprocess_shell", side_effect=spawn),
            patch("hydra_code.tools.command_tools._WindowsJobObject", return_value=None),
            patch("hydra_code.tools.command_tools._kill_process_tree", new_callable=AsyncMock) as kill,
        ):
            with self.assertRaisesRegex(RuntimeError, "会话已重置"):
                await manager.start("echo", ".")
            self.assertEqual(manager.list_jobs(), [])
            kill.assert_awaited_once_with(proc)

    async def test_context_reset_immediately_detaches_jobs_before_async_cleanup(self):
        with TemporaryDirectory() as tmp:
            coord = DynamicCoordinator(Config(auto_approve=True), tmp, interactive=False)
            manager = coord.tool_registry.get("run_command").job_manager
            old = BackgroundJob("old", "old", tmp, MagicMock(), None, buffer="previous output")
            exited = BackgroundJob("done", "done", tmp, MagicMock(), None)
            exited.done_event.set()
            new = BackgroundJob("next", "new", tmp, MagicMock(), None)
            with patch("hydra_code.tools.command_tools._kill_process_tree", new_callable=AsyncMock) as kill:
                try:
                    manager._jobs.update(old=old, done=exited)
                    waiting = asyncio.create_task(manager.wait_or_status("old", wait_seconds=1))
                    await asyncio.sleep(0)
                    coord.reset_context(None)
                    self.assertEqual(manager.list_jobs(), [])
                    manager._jobs["next"] = new
                    await asyncio.gather(*coord._bg_close_tasks)
                    self.assertIsNone(await waiting)
                    kill.assert_awaited_once_with(old.process)
                    self.assertIsNone(await manager.wait_or_status("old"))
                    self.assertIsNone(await manager.wait_or_status("done"))
                    self.assertTrue(old.stopped)
                    self.assertTrue(new.is_running)
                    self.assertEqual([j["job_id"] for j in manager.list_jobs()], ["next"])
                finally:
                    new.done_event.set()
                    await coord.aclose()

    async def test_utf8_boundary_cancel_bg_decoder_stop_and_rg_options(self):
        text = "你好世界" * 20
        raw = text.encode("utf-8")
        decoded = _decode_bounded_output(raw[:7], raw[8:], 1)
        self.assertNotIn("\ufffd", decoded)
        self.assertIn("已丢弃中间 1 字节", decoded)

        fake_proc = MagicMock()
        fake_proc.pid = 99999
        fake_proc.returncode = None
        fake_proc.stdout = None
        fake_proc.stderr = None
        fake_proc.communicate = AsyncMock(side_effect=asyncio.CancelledError())
        with (
            patch("hydra_code.tools.command_tools.asyncio.create_subprocess_shell", AsyncMock(return_value=fake_proc)),
            patch("hydra_code.tools.command_tools._kill_process_tree", AsyncMock()) as killer,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await RunCommandTool()._run_single_command("sleep 10", ".", 5)
            killer.assert_awaited_once_with(fake_proc)

        split_bytes = "中文测试".encode("utf-8")
        reader = asyncio.StreamReader()
        reader.feed_data(split_bytes[:2])
        async def _feed_rest():
            await asyncio.sleep(0.01)
            reader.feed_data(split_bytes[2:])
            reader.feed_eof()
        bg_proc = MagicMock()
        bg_proc.stdout = reader
        bg_proc.wait = AsyncMock(return_value=0)
        bg_proc.returncode = 0
        mgr = BackgroundJobManager()
        job = BackgroundJob(job_id="j1", command="echo", working_dir=".", process=bg_proc, job_obj=None)
        mgr._jobs["j1"] = job
        feeder = asyncio.create_task(_feed_rest())
        await mgr._drain_job(job)
        await feeder
        self.assertEqual(job.buffer, "中文测试")
        self.assertFalse(job.is_running)
        await mgr.stop("j1")
        self.assertFalse(job.stopped)

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "a.txt"
            target.write_text("demo", encoding="utf-8")
            b64_line = base64.b64encode("命中中文\n".encode("gbk")).decode("ascii")
            ev_lines = [
                json.dumps({"type": "begin", "data": {"path": {"text": str(target)}}}),
                json.dumps({"type": "match", "data": {"line_number": 1, "lines": {"bytes": b64_line}}}),
                json.dumps({"type": "end", "data": {}}),
            ]
            rg_reader = asyncio.StreamReader()
            rg_reader.feed_data(("\n".join(ev_lines) + "\n").encode("utf-8"))
            rg_reader.feed_eof()
            rg_proc = MagicMock()
            rg_proc.stdout = rg_reader
            rg_proc.returncode = 0
            rg_proc.wait = AsyncMock(return_value=0)
            with patch("hydra_code.tools.codebase_tools.asyncio.create_subprocess_exec", AsyncMock(return_value=rg_proc)) as mock_exec:
                out = await SearchCodebaseTool()._search_with_ripgrep("rg", "hit", target, base, "*.txt", 0, 10)
            self.assertIsNotNone(out)
            self.assertIn("命中中文", "\n".join(out[0]))
            self.assertEqual(mock_exec.call_args.kwargs["stderr"], asyncio.subprocess.DEVNULL)
            self.assertEqual(mock_exec.call_args.kwargs["cwd"], str(base))


class IgnoreAndCheckpointP1Tests(IsolatedAsyncioTestCase):
    async def test_invalid_glob_char_class_and_negated_dir_rule(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".gitignore").write_text("*\n!sub/\n!keep.txt\n", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "secret.txt").write_text("no", encoding="utf-8")
            (root / "keep.txt").write_text("yes", encoding="utf-8")
            matcher = GitIgnoreMatcher(root)
            self.assertFalse(matcher.is_ignored("sub", is_dir=True))
            self.assertTrue(matcher.is_ignored("sub/secret.txt", is_dir=False))
            self.assertFalse(matcher.is_ignored("keep.txt", is_dir=False))

            for bad_pat in ("file[].txt", "file[z-a].txt", "file[!a-z].txt"):
                res = await SearchFilesTool().execute({"pattern": bad_pat}, str(root))
                self.assertTrue(res.success)

    async def test_large_dir_move_then_child_edit_and_file_replaced_by_dir_undo(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = ToolRegistry(auto_approve=True)
            for tool in get_default_tools():
                registry.register(tool)

            big_src = root / "big_src"
            big_src.mkdir()
            for i in range(51):
                (big_src / f"f{i}.txt").write_text(f"orig-{i}", encoding="utf-8")
            big_dst = root / "big_dst"

            registry.begin_turn("move big then edit")
            await registry.execute(
                ToolCall("m1", "move_file", {"source": str(big_src), "destination": str(big_dst)}),
                str(root), role="fast",
            )
            await registry.execute(
                ToolCall("r1", "read_file", {"file_path": str(big_dst / "f0.txt")}),
                str(root), role="fast",
            )
            await registry.execute(
                ToolCall("e1", "edit_file", {"file_path": str(big_dst / "f0.txt"), "old_content": "orig-0", "new_content": "mod-0"}),
                str(root), role="fast",
            )
            await registry.execute(
                ToolCall("w1", "write_file", {"file_path": str(big_dst / "extra.txt"), "content": "extra"}),
                str(root), role="fast",
            )
            await registry.execute(
                ToolCall("d1", "delete_file", {"file_path": str(big_dst / "f1.txt")}),
                str(root), role="fast",
            )
            ok, logs = registry.checkpoints.undo(1)
            self.assertTrue(ok, "\n".join(logs))
            self.assertFalse(big_dst.exists())
            self.assertEqual((big_src / "f0.txt").read_text(encoding="utf-8"), "orig-0")
            self.assertEqual((big_src / "f1.txt").read_text(encoding="utf-8"), "orig-1")
            self.assertFalse((big_src / "extra.txt").exists())

            victim = root / "node"
            victim.write_text("file-content", encoding="utf-8")
            registry.begin_turn("replace file with dir")
            await registry.execute(ToolCall("df", "delete_file", {"file_path": str(victim)}), str(root), role="fast")
            await registry.execute(ToolCall("cd", "create_directory", {"directory_path": str(victim)}), str(root), role="fast")
            self.assertTrue(victim.is_dir())
            ok2, logs2 = registry.checkpoints.undo(1)
            self.assertTrue(ok2, "\n".join(logs2))
            self.assertTrue(victim.is_file())
            self.assertEqual(victim.read_text(encoding="utf-8"), "file-content")


class OrchestrationCliSessionMemoryP1Tests(IsolatedAsyncioTestCase):
    async def test_parallel_dir_salvage_and_leader_plan_mode_and_reset_context(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = ToolRegistry(auto_approve=True)
            for tool in get_default_tools():
                registry.register(tool)

            opus, _ = make_agent(
                ModelRole.OPUS,
                reply("analysis"),
                reply(None),
                reply(None, ToolCall("mk", "write_file", {"file_path": "pkg/a.py", "content": "x=1\n"})),
                reply("已补齐 pkg"),
            )
            par = ParallelCollaborator({ModelRole.OPUS: opus}, registry, str(root), interactive=False)
            par.state = CollaborationState("req")
            mod = ModuleSpec(name="pkg_mod", description="d", interface="i", role=ModelRole.FAST, target_files=["pkg"])
            task = ParallelTask(id="module_0", description="d", role=ModelRole.FAST, status=TaskStatus.FAILED)
            par.architecture = SimpleNamespace(modules=[mod], interfaces={}, tech_stack="")
            par.tasks = {"module_0": task}
            with redirect_stdout(StringIO()):
                out = await par._integrate_modules("req", "ctx")
            self.assertIsNone(par.last_error)
            self.assertIn("已补齐 pkg", out)

            leader = LeaderCollaborator({ModelRole.OPUS: opus, ModelRole.FAST: opus}, registry, str(root), interactive=False)
            registry.plan_mode = True
            _, msgs, meta = await leader._process_leader_tool_calls(
                [
                    ToolCall("d1", "delegate_task", {"worker_role": "fast", "task_description": "x"}),
                    ToolCall("t1", "take_over", {"reason": "r"}),
                ],
                opus,
                1,
                MagicMock(),
            )
            self.assertIn("只读规划模式", msgs[0].content)
            self.assertIn("只读规划模式", msgs[1].content)
            self.assertFalse(meta["any_mutated"])
            registry.plan_mode = False

            coord = DynamicCoordinator(Config(auto_approve=True), str(root), interactive=False)
            coord.tool_registry._session_allowed_tools.add("write_file")
            coord.tool_registry._denied.add(("run_command", "{}"))
            run_cmd = coord.tool_registry.get("run_command")
            with patch.object(run_cmd.job_manager, "cleanup_all", AsyncMock()) as mock_clean:
                coord.reset_context(None)
                await asyncio.sleep(0)
                mock_clean.assert_awaited_once()
            self.assertEqual(coord.tool_registry._session_allowed_tools, set())
            self.assertEqual(coord.tool_registry._denied, set())

            guarded = guard_messages_for_window(
                [
                    Message(Role.SYSTEM, "sys"),
                    Message(Role.USER, "old " + "a" * 3000),
                    Message(Role.ASSISTANT, "", tool_calls=[ToolCall("c1", "read_file", {"file_path": "a"})]),
                    Message(Role.TOOL, "x" * 12000, tool_call_id="c1"),
                    Message(Role.USER, "latest"),
                ],
                context_window=8192,
            )
            self.assertEqual(guarded[-1].content, "latest")
            tool_ids_in_call = {tc.id for m in guarded if m.tool_calls for tc in m.tool_calls}
            for m in guarded:
                if m.role == Role.TOOL:
                    self.assertIn(m.tool_call_id, tool_ids_in_call)

    def test_stdin_utf8_key_sharing_numeric_session_prefix_and_memory(self):
        fake_stdin = SimpleNamespace(buffer=BytesIO("中文审查".encode("utf-8")))
        with patch.object(sys, "stdin", fake_stdin):
            self.assertEqual(cli._read_piped_stdin(), "中文审查")

        cfg = Config(
            models={
                "中文模型": ModelProfile(name="中文模型", provider="openai", api_key_ref="dpapi:shared"),
                "other": ModelProfile(name="other", provider="openai", api_key_ref="dpapi:shared"),
            }
        )
        self.assertTrue(cli._is_secret_ref_shared(cfg, "dpapi:shared"))
        with patch.object(credential_store, "set_secret", return_value="dpapi:model-abc") as mock_set:
            ref = cli._stage_cli_secret("中文模型", "sk-123")
        self.assertEqual(ref, "dpapi:model-abc")
        self.assertTrue(mock_set.call_args.args[0].startswith("model-"))

        with TemporaryDirectory() as tmp:
            with patch.object(Path, "home", return_value=Path(tmp)):
                s_path = session_store.get_sessions_dir() / "2026122801.json"
                s_path.parent.mkdir(parents=True, exist_ok=True)
                s_path.write_text(
                    json.dumps({"session_id": "2026122801", "working_dir": tmp, "messages": []}),
                    encoding="utf-8",
                )
                loaded = session_store.load_session("20261228", working_dir=tmp)
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded["session_id"], "2026122801")

        with patch("hydra_code.memory._has_local_cl100k_cache", return_value=False), patch(
            "hydra_code.memory._encoder", None
        ), patch("hydra_code.memory._encoder_failed", False), patch("hydra_code.memory.tiktoken.get_encoding") as mock_enc:
            self.assertIsNone(_get_encoder())
            mock_enc.assert_not_called()

        self.assertGreater(count_tokens("<|endoftext|>hello"), 0)

        mem = ConversationMemory(max_messages=2, max_tokens=200)
        for i in range(10):
            mem.add_message(MessageType.USER, f"msg-{i}-" + "x" * 60)
        self.assertLess(len(mem.messages), 10)

        tc = ToolCall("c1", "read_file", {"file_path": "a.py"})
        mm = MemoryMessage(MessageType.ASSISTANT, "", tool_calls=[tc])
        self.assertGreater(mm.token_count, 0)
