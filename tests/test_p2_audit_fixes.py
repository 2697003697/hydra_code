"""P2 审计缺陷边界与体验回归测试。"""

import asyncio
import json
import os
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from hydra_code import cli, session_store, stats
from hydra_code.chat import ChatSession
from hydra_code.clients.base import Message, Role, TokenUsage, ToolCall
from hydra_code.clients.openai_compatible import OpenAICompatibleClient
from hydra_code.codebase.mentions import expand_at_mentions
from hydra_code.config import Config, ModelProfile, RoleConfig, create_sample_config
from hydra_code.input_handler import HydraCompleter, _collect_workspace_files, create_prompt_session
from hydra_code.orchestration.coordinator import DynamicCoordinator
from hydra_code.orchestration.leader import LeaderCollaborator
from hydra_code.orchestration.parallel import ParallelCollaborator, ParallelTask, TaskStatus
from hydra_code.orchestration.roles import ModelRole
from hydra_code.orchestration.utils import extract_json
from hydra_code.tools import ToolRegistry, ToolResult, get_default_tools
from hydra_code.tools.file_tools import MAX_COUNTED_BYTES, ReadFileTool
from hydra_code.ui import ui
from hydra_code.web.server import _check_host_and_origin, create_app

from tests.test_mode_stability import make_agent, reply


class WebBackendP2Tests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.home_dir = Path(self._tmp.name) / "home"
        self.work_dir = Path(self._tmp.name) / "work"
        self.home_dir.mkdir()
        self.work_dir.mkdir()
        self._env_patch = patch.object(os, "environ", os.environ | {"HYDRA_HOME": str(self.home_dir)})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_model_name_dots_rejected_and_port80_origin_check(self):
        app = create_app(config=Config(), working_dir=self.work_dir, bootstrap_token="tok-p2")
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            auth = client.post("/api/auth/bootstrap", json={"token": "tok-p2"})
            client.headers["Authorization"] = f"Bearer {auth.json()['session_token']}"
            for bad in (".", ".."):
                r = client.post(
                    "/api/models",
                    json={"name": bad, "provider": "openai", "base_url": "https://x.test/v1", "model_name": "m"},
                )
                self.assertEqual(r.status_code, 400)

        self.assertIsNotNone(
            _check_host_and_origin(
                {"host": "localhost", "origin": "http://localhost:9999"},
                method="POST",
                scheme="http",
            )
        )
        self.assertIsNone(
            _check_host_and_origin(
                {"host": "localhost", "origin": "http://localhost"},
                method="POST",
                scheme="http",
            )
        )
        self.assertIsNotNone(
            _check_host_and_origin(
                {"host": "localhost", "referer": "http://localhost:8080/page"},
                method="POST",
                scheme="http",
            )
        )

    def test_plan_mode_user_message_routes_to_plan_and_mutations_broadcast(self):
        cfg = Config(
            models={
                "m1": ModelProfile(
                    name="m1", provider="openai", api_key_ref="env:P2_KEY",
                    base_url="https://api.example/v1", model_name="demo",
                )
            },
            role_configs={
                "fast": RoleConfig(
                    role="fast", use_model=None, provider="openai",
                    api_key_ref="env:P2_KEY", base_url="https://old.example/v1",
                    model_name="old", context_window=8192, reasoning_effort="low",
                )
            },
        )
        app = create_app(config=cfg, working_dir=self.work_dir, bootstrap_token="tok-bc")
        state = app.state.workbench

        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            auth = client.post("/api/auth/bootstrap", json={"token": "tok-bc"})
            client.headers["Authorization"] = f"Bearer {auth.json()['session_token']}"
            headers = {
                "host": "127.0.0.1:8765",
                "origin": "http://127.0.0.1:8765",
            }
            with patch.object(state, "broadcast_state", wraps=state.broadcast_state) as mock_bc:
                r_roles = client.put("/api/roles", json={"roles": {"fast": "m1"}})
                self.assertEqual(r_roles.status_code, 200)
                rc = state.config.role_configs["fast"]
                self.assertEqual(rc.use_model, "m1")
                self.assertIsNone(rc.context_window)
                self.assertIsNone(rc.base_url)
                self.assertEqual(rc.reasoning_effort, "low")

                r_create = client.post(
                    "/api/models",
                    json={"name": "m2", "provider": "openai", "base_url": "https://x.test/v1", "model_name": "m2"},
                )
                self.assertEqual(r_create.status_code, 200)
                r_upd = client.put("/api/models/m2", json={"model_name": "m2-v2"})
                self.assertEqual(r_upd.status_code, 200)
                r_del = client.delete("/api/models/m2")
                self.assertEqual(r_del.status_code, 200)
                r_undo = client.post("/api/undo", json={"steps": 1})
                self.assertEqual(r_undo.status_code, 200)
                self.assertGreaterEqual(mock_bc.call_count, 5)

            state.session.plan_mode = True
            ticket = client.post("/api/auth/ws-ticket").json()["ticket"]
            with (
                client.websocket_connect(f"/ws/session?ticket={ticket}", headers=headers) as ws,
                patch.object(state.session, "generate_plan", AsyncMock(return_value="## 执行方案\n1. 测试")),
            ):
                ws.receive_json()
                ws.send_json({"type": "user_message", "content": "规划一下重构"})
                saw_plan_ready = False
                req_id = ""
                for _ in range(10):
                    ev = ws.receive_json()
                    if ev["type"] == "plan_ready":
                        saw_plan_ready = True
                    elif ev["type"] == "plan_confirm_request":
                        req_id = ev["request_id"]
                        break
                self.assertTrue(saw_plan_ready)
                self.assertTrue(req_id)
                ws.send_json({"type": "plan_response", "request_id": req_id, "action": "cancel"})
                for _ in range(10):
                    ev = ws.receive_json()
                    if ev["type"] == "turn_complete":
                        break


class CliChatAndInputP2Tests(IsolatedAsyncioTestCase):
    async def test_plan_mode_restores_permission_and_avoids_double_expand_or_print(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "note.txt"
            target.write_text("HELLO_ONCE", encoding="utf-8")

            reg = ToolRegistry(auto_approve=True)
            reg.plan_mode = True
            self.assertEqual(reg.permission_mode, "plan")
            reg.plan_mode = False
            self.assertEqual(reg.permission_mode, "turbo")

            reg.permission_mode = "auto"
            reg.permission_mode = "plan"
            reg.plan_mode = False
            self.assertEqual(reg.permission_mode, "auto")

            cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
            session = ChatSession(cfg, str(root), interactive=False)
            seen_prompts: list[str] = []

            async def _fake_stream(**kwargs):
                seen_prompts.append(kwargs["messages"][-1].content)
                cb = kwargs.get("on_content")
                if cb:
                    cb("PLAN_BODY_UNIQUE")
                return Message(Role.ASSISTANT, content="PLAN_BODY_UNIQUE")

            agent = make_agent(ModelRole.FAST)[0]
            agent.client.chat_stream = AsyncMock(side_effect=_fake_stream)
            session.coordinator.agents = {ModelRole.FAST: agent}
            session.plan_mode = True
            buf = StringIO()
            with redirect_stdout(buf):
                await session.process_message("查看 @note.txt")
            self.assertEqual(len(seen_prompts), 1)
            self.assertEqual(seen_prompts[0].count("<attached_context>"), 1)
            self.assertEqual(buf.getvalue().count("PLAN_BODY_UNIQUE"), 1)

    async def test_input_completer_dotfiles_slash_at_and_hydra_home_history(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "custom_home"
            (root / ".gitignore").write_text("", encoding="utf-8")
            (root / ".env.example").write_text("A=1", encoding="utf-8")
            (root / "app.py").write_text("x=1", encoding="utf-8")

            self.assertIn(".env.example", _collect_workspace_files(root, ".env"))
            completer = HydraCompleter(root, Config())
            self.assertTrue(any(t == "app.py" for t, _, _ in completer.iter_suggestions("/plan @app")))
            self.assertTrue(any(t == "app.py" for t, _, _ in completer.iter_suggestions("/compact @app")))

            with (
                patch.object(os, "environ", os.environ | {"HYDRA_HOME": str(home)}),
                patch("hydra_code.input_handler.PromptSession") as mock_ps,
            ):
                create_prompt_session(root, Config(), no_color=True)
                if mock_ps.called:
                    hist = mock_ps.call_args.kwargs["history"]
                    self.assertEqual(Path(hist.filename).parent, home)
                    self.assertTrue(home.is_dir())

    async def test_cli_model_use_clears_inline_overrides_and_compact_saves(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            work = Path(tmp) / "work"
            home.mkdir()
            work.mkdir()
            cfg = Config(
                models={
                    "m1": ModelProfile(name="m1", provider="openai", api_key_ref="env:K", base_url="https://x/v1", model_name="m1")
                },
                role_configs={
                    "fast": RoleConfig(
                        role="fast", use_model=None, provider="openai", api_key_ref="env:K",
                        base_url="https://old/v1", model_name="old", context_window=4096, reasoning_effort="high",
                    )
                },
            )
            with patch.object(os, "environ", os.environ | {"HYDRA_HOME": str(home), "K": "sk-dummy"}):
                session = ChatSession(cfg, str(work), interactive=False)
                session.messages.append(Message(Role.USER, "hello"))
                session.messages.append(Message(Role.ASSISTANT, "world"))
                prompts = iter(["/model use fast m1", "/compact", "/exit"])
                with (
                    patch.object(cli, "is_prompt_toolkit_available", return_value=False),
                    patch("hydra_code.cli.Prompt.ask", side_effect=lambda *a, **kw: next(prompts)),
                    patch.object(session, "compact_conversation", AsyncMock(return_value=(True, "已压缩"))),
                    patch.object(session, "save_to_store") as mock_save,
                    patch.object(cli, "_create_session", return_value=session),
                    redirect_stdout(StringIO()),
                ):
                    await cli.run_interactive(cfg, working_dir=work, auto_approve=True)
                rc = cfg.role_configs["fast"]
                self.assertEqual(rc.use_model, "m1")
                self.assertIsNone(rc.context_window)
                self.assertIsNone(rc.base_url)
                self.assertEqual(rc.reasoning_effort, "high")
                mock_save.assert_called()


class OrchestrationP2Tests(IsolatedAsyncioTestCase):
    async def test_loop_finish_gets_extra_wrap_up_turn(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            opus, stream = make_agent(
                ModelRole.OPUS,
                reply(None, ToolCall("l1", "list_directory", {"path": "."})),
                reply(None, ToolCall("f1", "finish_task", {"summary": "WRAP_OK"})),
            )
            reg = ToolRegistry(auto_approve=True)
            for t in get_default_tools():
                reg.register(t)
            leader = LeaderCollaborator({ModelRole.OPUS: opus}, reg, str(root), max_steps=1, interactive=True)
            with (
                patch("hydra_code.orchestration.leader.LoopDetector.record_turn", return_value=("halt", "stuck")),
                patch.object(ui, "prompt_loop_intervention", AsyncMock(return_value=("finish", ""))),
                redirect_stdout(StringIO()),
            ):
                out = await leader.execute("task")
            self.assertEqual(out, "WRAP_OK")
            self.assertEqual(stream.await_count, 2)

            cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")
            session = ChatSession(cfg, str(root), interactive=True, max_turns=1)
            fast_s, s_stream = make_agent(
                ModelRole.FAST,
                reply(None, ToolCall("l2", "list_directory", {"path": "."})),
                reply("SINGLE_WRAP_OK"),
            )
            session.coordinator.agents = {ModelRole.FAST: fast_s}
            with (
                patch("hydra_code.chat.LoopDetector.record_turn", return_value=("halt", "stuck")),
                patch.object(ui, "prompt_loop_intervention", AsyncMock(return_value=("finish", ""))),
                redirect_stdout(StringIO()),
            ):
                await session._process_single_model()
            self.assertEqual(session.last_response, "SINGLE_WRAP_OK")
            self.assertEqual(s_stream.await_count, 2)

            coord = DynamicCoordinator(Config(auto_approve=True), str(root), interactive=True)
            fast_c, c_stream = make_agent(
                ModelRole.FAST,
                reply(None, ToolCall("l3", "list_directory", {"path": "."})),
                reply("AUTO_WRAP_OK"),
            )
            coord.agents = {ModelRole.FAST: fast_c}
            with (
                patch("hydra_code.orchestration.coordinator.LoopDetector.record_turn", return_value=("halt", "stuck")),
                patch.object(ui, "prompt_loop_intervention", AsyncMock(return_value=("finish", ""))),
                redirect_stdout(StringIO()),
            ):
                out_c = await coord._quick_response("task", max_turns=1, interactive=True)
            self.assertEqual(out_c, "AUTO_WRAP_OK")
            self.assertEqual(c_stream.await_count, 2)

    async def test_parallel_reset_tasks_dual_key_scope_and_extract_json_backtrack(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg = ToolRegistry(auto_approve=True)
            par = ParallelCollaborator({}, reg, str(root), interactive=False)
            par.tasks["stale"] = ParallelTask(id="stale", description="old", role=ModelRole.FAST, status=TaskStatus.FAILED)
            with redirect_stdout(StringIO()):
                await par.execute("req")
            self.assertEqual(par.tasks, {})

            dual_call = ToolCall("cd", "create_directory", {"file_path": "allowed.py", "directory_path": "forbidden"})
            self.assertIsNotNone(par._check_write_scope(dual_call, ["allowed.py"]))
            leader = LeaderCollaborator({}, reg, str(root), interactive=False)
            self.assertIsNotNone(leader._check_write_scope(dual_call, ["allowed.py"]))

        raw = 'prefix {not json} then {"complexity": "simple", "strategy": "single"}'
        extracted = extract_json(raw)
        self.assertIsNotNone(extracted)
        self.assertEqual(json.loads(extracted)["complexity"], "simple")


class IsolationBoundedReadStatsStreamConfigP2Tests(IsolatedAsyncioTestCase):
    async def test_spill_dir_isolated_between_registries(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg_a = ToolRegistry(auto_approve=True, interactive=False)
            reg_b = ToolRegistry(auto_approve=True, interactive=False)
            reg_a.register(ReadFileTool())
            reg_b.register(ReadFileTool())
            self.addAsyncCleanup(reg_a.aclose)
            self.addAsyncCleanup(reg_b.aclose)

            big_res = ToolResult(True, "x" * 10000)
            reg_a._spill_large_output("call-a", big_res)
            spill_path = big_res.metadata["spill_path"]

            ok_a = await reg_a.execute(ToolCall("r1", "read_file", {"file_path": spill_path}), str(root), "fast")
            self.assertTrue(ok_a.success)

            blocked_b = await reg_b.execute(ToolCall("r2", "read_file", {"file_path": spill_path}), str(root), "fast")
            self.assertFalse(blocked_b.success)
            self.assertIn("Path traversal denied", blocked_b.error)

    async def test_read_file_large_line_cap_and_mentions_bounded_read(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            huge = root / "huge.log"
            payload = ("line\n" * 600_000)
            huge.write_text(payload, encoding="utf-8")
            self.assertGreater(huge.stat().st_size, MAX_COUNTED_BYTES)

            res = await ReadFileTool().execute({"file_path": str(huge), "offset": 1, "limit": 5}, str(root))
            self.assertTrue(res.success)
            self.assertIn("+ 行", res.output)

            expanded, attached = expand_at_mentions("检查 @huge.log", root, max_file_chars=200, max_total_chars=500)
            self.assertEqual(len(attached), 1)
            self.assertIn("已截断", attached[0][1])
            self.assertLess(len(expanded), 1200)

    def test_session_store_rejects_null_role_and_stats_scope_and_sample_config_mkdir(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_msg = root / "bad_msg.json"
            bad_msg.write_text(json.dumps({"session_id": "b1", "messages": [{"role": None, "content": "hi"}]}), encoding="utf-8")
            self.assertIsNone(session_store._load_and_validate_session_file(bad_msg))

            bad_mem = root / "bad_mem.json"
            bad_mem.write_text(
                json.dumps({"session_id": "b2", "messages": [], "memory": {"messages": [{"role": None, "content": "x"}]}}),
                encoding="utf-8",
            )
            self.assertIsNone(session_store._load_and_validate_session_file(bad_mem))

            before_calls = stats.get_stats().total_calls
            with stats.use_stats_scope() as (t_stats, s_stats):
                stats.record_call("OPUS")
                stats.record_usage("opus", TokenUsage(prompt_tokens=10, completion_tokens=5))
                self.assertEqual(list(t_stats.calls_by_role.keys()), ["opus"])
                self.assertEqual(s_stats.usage_by_role["opus"].prompt_tokens, 10)
            self.assertEqual(stats.get_stats().total_calls, before_calls)

            nested_home = root / "new" / "nested" / "home"
            with patch.object(os, "environ", os.environ | {"HYDRA_HOME": str(nested_home)}):
                create_sample_config()
            self.assertTrue((nested_home / ".hydra-code").is_file())

    async def test_chat_stream_closes_stream_on_cancel(self):
        closed = False

        class _CancellableStream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                await asyncio.sleep(0.01)
                delta = SimpleNamespace(content="a", reasoning_content=None, tool_calls=None)
                return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

            async def close(self):
                nonlocal closed
                closed = True

        client = OpenAICompatibleClient("k", "https://api.example/v1", "m", provider="openai")
        client._client = MagicMock()
        client._client.chat.completions.create = AsyncMock(return_value=_CancellableStream())
        task = asyncio.create_task(client.chat_stream([Message(Role.USER, "hi")]))
        await asyncio.sleep(0.03)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed)
