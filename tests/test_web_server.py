import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hydra_code import session_store, stats
from hydra_code.clients.base import Message, Role, TokenUsage, ToolCall
from hydra_code.config import Config, ModelProfile, RoleConfig, save_config
from hydra_code.web.server import create_app, validate_bind_host


class _FakeStreamClient:
    """用于 WebSocket 端到端审批测试的最小流式模型桩。"""

    def __init__(self, responses: list[Message]):
        self._responses = list(responses)
        self._idx = 0

    async def chat_stream(
        self,
        messages,
        tools=None,
        max_tokens=4096,
        temperature=0.0,
        on_content=None,
        on_thinking=None,
        on_tool_update=None,
    ):
        resp = self._responses[self._idx]
        self._idx += 1
        if resp.reasoning_content and on_thinking:
            on_thinking(resp.reasoning_content)
        if resp.content and on_content:
            on_content(resp.content)
        if resp.tool_calls and on_tool_update:
            on_tool_update(resp.tool_calls[0].name, "{}")
        return resp

    async def aclose(self):
        return None


class WebServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home_dir = Path(self._tmp.name) / "home"
        self.work_dir = Path(self._tmp.name) / "proj"
        self.other_dir = Path(self._tmp.name) / "other"
        self.home_dir.mkdir(parents=True)
        self.work_dir.mkdir(parents=True)
        self.other_dir.mkdir(parents=True)
        self._home_patch = patch.object(Path, "home", return_value=self.home_dir)
        self._home_patch.start()
        # 本地设置的 HYDRA_HOME 优先于 Path.home()，删除与自动清理只能触及测试存档。
        home_override = patch.dict(os.environ, {"HYDRA_HOME": str(self.home_dir)})
        home_override.start()
        self.addCleanup(home_override.stop)
        stats.reset_session_stats()

    def tearDown(self):
        self._home_patch.stop()
        self._tmp.cleanup()

    def _make_client(self, config: Config | None = None, *, auto_approve: bool | None = None):
        cfg = config if config is not None else Config(single_model_mode=True, default_work_mode="fast")
        app = create_app(
            config=cfg,
            working_dir=self.work_dir,
            auto_approve=auto_approve,
            bootstrap_token="test-bootstrap-token-123",
        )
        return TestClient(app, base_url="http://127.0.0.1:8765"), app

    def _login(self, client: TestClient) -> str:
        resp = client.post("/api/auth/bootstrap", json={"token": "test-bootstrap-token-123"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("set-cookie", {k.lower() for k in resp.headers.keys()})
        token = resp.json()["session_token"]
        self.assertTrue(token)
        client.headers["Authorization"] = f"Bearer {token}"
        return token

    def _ws_url(self, client: TestClient) -> str:
        ticket_resp = client.post("/api/auth/ws-ticket")
        self.assertEqual(ticket_resp.status_code, 200)
        return f"/ws/session?ticket={ticket_resp.json()['ticket']}"

    def test_auth_bootstrap_one_time_token_and_bearer_ws_ticket(self):
        client, _ = self._make_client()
        self.assertEqual(client.get("/api/health").status_code, 200)
        self.assertEqual(client.get("/api/config").status_code, 401)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect("/ws/session", headers={"host": "127.0.0.1:8765"}):
                pass
        self.assertEqual(ctx.exception.code, 4401)

        index_resp = client.get("/")
        self.assertEqual(index_resp.status_code, 200)
        self.assertNotIn("set-cookie", {k.lower() for k in index_resp.headers.keys()})

        token = self._login(client)
        self.assertEqual(client.get("/api/config").status_code, 200)

        # 一次性令牌不可二次复用
        client2 = TestClient(client.app, base_url="http://127.0.0.1:8765")
        reuse_resp = client2.post("/api/auth/bootstrap", json={"token": "test-bootstrap-token-123"})
        self.assertEqual(reuse_resp.status_code, 403)
        self.assertTrue(token)

    def test_host_origin_and_loopback_guardrails(self):
        with self.assertRaises(ValueError):
            validate_bind_host("0.0.0.0")
        with self.assertRaises(ValueError):
            validate_bind_host("192.168.1.10")
        self.assertEqual(validate_bind_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(validate_bind_host("localhost"), "localhost")
        self.assertEqual(validate_bind_host("::1"), "::1")

        client, _ = self._make_client()
        self._login(client)

        bad_host = client.get("/api/config", headers={"host": "evil.com:8765"})
        self.assertEqual(bad_host.status_code, 403)

        bad_origin = client.post(
            "/api/models",
            json={
                "name": "m1",
                "provider": "openai",
                "base_url": "https://example.com/v1",
                "model_name": "gpt-4o",
            },
            headers={"origin": "https://evil.com"},
        )
        self.assertEqual(bad_origin.status_code, 403)

        bad_port_origin = client.post(
            "/api/models",
            json={
                "name": "m1",
                "provider": "openai",
                "base_url": "https://example.com/v1",
                "model_name": "gpt-4o",
            },
            headers={"origin": "http://127.0.0.1:9999"},
        )
        self.assertEqual(bad_port_origin.status_code, 403)

        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect(
                "/ws/session",
                headers={"host": "127.0.0.1:8765", "origin": "https://evil.com"},
            ):
                pass
        self.assertEqual(ctx.exception.code, 4403)

    def test_models_credentials_never_echoed_and_test_connection_redacts_errors(self):
        secret_value = "sk-super-secret-value-9876"
        client, app = self._make_client()
        self._login(client)

        create_resp = client.post(
            "/api/models",
            json={
                "name": "ds-main",
                "provider": "deepseek",
                "base_url": "https://api.deepseek.com/v1",
                "model_name": "deepseek-chat",
                "api_key": secret_value,
                "input_price_per_1m": 0.27,
                "output_price_per_1m": 1.1,
            },
        )
        self.assertEqual(create_resp.status_code, 200)
        self.assertNotIn(secret_value, create_resp.text)
        cfg_resp = client.get("/api/config")
        self.assertEqual(cfg_resp.status_code, 200)
        self.assertNotIn(secret_value, cfg_resp.text)

        cfg_data = cfg_resp.json()
        model_info = cfg_data["models"][0]
        self.assertTrue(model_info["secret"]["configured"])
        self.assertTrue(model_info["secret"]["ref"].startswith(("dpapi:", "keyring:")))
        self.assertIn("****", model_info["secret"]["hint"])

        config_path = self.home_dir / ".hydra-code"
        self.assertTrue(config_path.exists())
        disk_text = config_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_value, disk_text)
        self.assertNotIn("api_key:", disk_text)

        # 绑定角色后，更新描述不应丢失原有密钥
        role_resp = client.put("/api/roles", json={"roles": {"fast": "ds-main"}})
        self.assertEqual(role_resp.status_code, 200)
        self.assertTrue(role_resp.json()["config"]["roles"]["fast"]["configured"])

        upd_resp = client.put("/api/models/ds-main", json={"description": "主力模型"})
        self.assertEqual(upd_resp.status_code, 200)
        self.assertTrue(upd_resp.json()["model"]["secret"]["configured"])

        # 测试连通性：成功与异常均不泄露明文密钥
        ok_client = MagicMock()
        ok_client.chat = AsyncMock(return_value=Message(role=Role.ASSISTANT, content="pong"))
        ok_client.aclose = AsyncMock()
        with patch("hydra_code.web.server.create_client", return_value=ok_client):
            test_ok = client.post("/api/models/ds-main/test")
        self.assertEqual(test_ok.status_code, 200)
        self.assertTrue(test_ok.json()["ok"])
        self.assertEqual(test_ok.json()["reply_preview"], "pong")

        fail_client = MagicMock()
        fail_client.chat = AsyncMock(side_effect=RuntimeError(f"auth failed for {secret_value}"))
        fail_client.aclose = AsyncMock()
        with patch("hydra_code.web.server.create_client", return_value=fail_client):
            test_fail = client.post("/api/models/ds-main/test")
        self.assertEqual(test_fail.status_code, 200)
        self.assertFalse(test_fail.json()["ok"])
        self.assertNotIn(secret_value, test_fail.text)
        self.assertIn("****", test_fail.json()["error"])

        # clear_api_key 清除密钥
        clr_resp = client.put("/api/models/ds-main", json={"clear_api_key": True})
        self.assertEqual(clr_resp.status_code, 200)
        self.assertFalse(clr_resp.json()["model"]["secret"]["configured"])

        # 删除模型应自动解绑角色
        del_resp = client.delete("/api/models/ds-main")
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(del_resp.json()["config"]["models"], [])
        self.assertEqual(del_resp.json()["config"]["roles"]["fast"]["use_model"], "")

    def test_settings_files_diff_undo_and_cross_dir_resume(self):
        (self.work_dir / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
        (self.work_dir / "main.py").write_text("print('hi')\n", encoding="utf-8")
        (self.work_dir / "ignored.log").write_text("noise\n", encoding="utf-8")

        # 保存一条属于 other_dir 的历史会话
        session_store.save_session(
            "other-sess-01",
            {
                "working_dir": str(self.other_dir.resolve()),
                "mode": "fast",
                "leader_role": "opus",
                "messages": [{"role": "user", "content": "来自其他目录的消息"}],
            },
        )

        client, app = self._make_client()
        self._login(client)

        settings_resp = client.put(
            "/api/settings",
            json={"max_turns": 20, "auto_compact": False, "auto_approve": True},
        )
        self.assertEqual(settings_resp.status_code, 200)
        self.assertEqual(settings_resp.json()["config"]["settings"]["max_turns"], 20)
        self.assertFalse(settings_resp.json()["config"]["settings"]["auto_compact"])
        self.assertTrue(settings_resp.json()["state"]["auto_approve"])

        files_resp = client.get("/api/files?prefix=")
        self.assertEqual(files_resp.status_code, 200)
        files = files_resp.json()["files"]
        self.assertIn("main.py", files)
        self.assertNotIn("ignored.log", files)

        # 制造一个检查点并验证 /api/diff 与 /api/undo
        target = self.work_dir / "main.py"
        cp = app.state.workbench.session.coordinator.tool_registry.checkpoints
        cp.begin_turn("edit")
        paths = cp.capture_before("write_file", {"file_path": str(target)}, str(self.work_dir))
        target.write_text("print('changed')\n", encoding="utf-8")
        cp.mark_mutated(paths)

        diff_resp = client.get("/api/diff")
        self.assertEqual(diff_resp.status_code, 200)
        self.assertEqual(diff_resp.json()["checkpoint_count"], 1)
        self.assertTrue(any("changed" in line for line in diff_resp.json()["files"][0]["diff_lines"]))

        undo_resp = client.post("/api/undo", json={"steps": 1, "force": False})
        self.assertEqual(undo_resp.status_code, 200)
        self.assertTrue(undo_resp.json()["ok"])
        self.assertEqual(target.read_text(encoding="utf-8"), "print('hi')\n")

        # 默认仅列当前目录；all=true 可跨目录恢复并创建副本
        local_list = client.get("/api/sessions")
        self.assertEqual(local_list.json()["sessions"], [])
        all_list = client.get("/api/sessions?all=true")
        self.assertEqual(len(all_list.json()["sessions"]), 1)

        resume_fail = client.post("/api/sessions/other-sess-01/resume", json={"include_all": False})
        self.assertEqual(resume_fail.status_code, 404)
        resume_ok = client.post("/api/sessions/other-sess-01/resume", json={"include_all": True})
        self.assertEqual(resume_ok.status_code, 200)
        new_sid = resume_ok.json()["state"]["session_id"]
        self.assertNotEqual(new_sid, "other-sess-01")
        self.assertEqual(len(resume_ok.json()["state"]["messages"]), 1)

    def test_websocket_turn_with_diff_approval_and_turn_complete(self):
        with patch.object(os, "environ", os.environ | {"HYDRA_WEB_TEST_KEY": "env-test-secret"}):
            cfg = Config(
                single_model_mode=True,
                default_work_mode="fast",
                auto_approve=False,
                models={
                    "mock-fast": ModelProfile(
                        name="mock-fast",
                        provider="openai",
                        api_key_ref="env:HYDRA_WEB_TEST_KEY",
                        base_url="https://example.com/v1",
                        model_name="mock-model",
                    )
                },
                role_configs={"fast": RoleConfig(role="fast", use_model="mock-fast")},
            )
            save_config(cfg)
            target = self.work_dir / "note.txt"
            target.write_text("before\n", encoding="utf-8")

            fake_client = _FakeStreamClient([
                Message(
                    role=Role.ASSISTANT,
                    content="",
                    reasoning_content="准备更新文件",
                    tool_calls=[
                        ToolCall(
                            id="tc-1",
                            name="write_file",
                            arguments={"file_path": str(target), "content": "after\n"},
                        )
                    ],
                    usage=TokenUsage(prompt_tokens=10, completion_tokens=5),
                ),
                Message(
                    role=Role.ASSISTANT,
                    content="已更新 note.txt。",
                    usage=TokenUsage(prompt_tokens=12, completion_tokens=6),
                ),
            ])
            with patch("hydra_code.orchestration.coordinator.create_client", return_value=fake_client):
                client, _ = self._make_client(cfg, auto_approve=False)
                self._login(client)

                seen_types: list[str] = []
                approval_checked = False
                final_event = None
                with client.websocket_connect(
                    self._ws_url(client),
                    headers={
                        "host": "127.0.0.1:8765",
                        "origin": "http://127.0.0.1:8765",
                    },
                ) as ws:
                    welcome = ws.receive_json()
                    self.assertEqual(welcome["type"], "connected")
                    ws.send_json({"type": "user_message", "content": "把 @note.txt 改成 after"})
                    while True:
                        ev = ws.receive_json()
                        seen_types.append(ev["type"])
                        if ev["type"] == "approval_request":
                            self.assertEqual(ev["tool_name"], "write_file")
                            self.assertTrue(ev["allow_session"])
                            self.assertTrue(any("-before" in line["text"] for line in ev["preview"]))
                            self.assertTrue(any("+after" in line["text"] for line in ev["preview"]))
                            approval_checked = True
                            ws.send_json({
                                "type": "approval_response",
                                "request_id": ev["request_id"],
                                "decision": "once",
                            })
                        elif ev["type"] == "turn_complete":
                            final_event = ev
                            break

                self.assertTrue(approval_checked)
                self.assertEqual(target.read_text(encoding="utf-8"), "after\n")
                self.assertIn("turn_start", seen_types)
                self.assertIn("stats_update", seen_types)
                self.assertIn("thinking_delta", seen_types)
                self.assertIn("tool_result", seen_types)
                self.assertIsNotNone(final_event)
                self.assertEqual(final_event["response"], "已更新 note.txt。")
                self.assertIsNone(final_event["error"])
                self.assertEqual(final_event["checkpoint_count"], 1)

    def test_workspace_browse_endpoint_applies_cancels_and_handles_unsupported(self):
        client, _ = self._make_client()
        self._login(client)

        with patch(
            "hydra_code.web.server._pick_directory_dialog",
            new=AsyncMock(return_value=("cancelled", "")),
        ):
            r_cancel = client.post("/api/workspace/browse", json={"apply": True})
        self.assertEqual(r_cancel.status_code, 200)
        self.assertTrue(r_cancel.json()["ok"])
        self.assertTrue(r_cancel.json()["cancelled"])

        with patch(
            "hydra_code.web.server._pick_directory_dialog",
            new=AsyncMock(return_value=("unsupported", "无图形界面")),
        ):
            r_unsup = client.post("/api/workspace/browse", json={"apply": True})
        self.assertEqual(r_unsup.status_code, 200)
        self.assertFalse(r_unsup.json()["ok"])
        self.assertFalse(r_unsup.json()["supported"])
        self.assertIn("无图形界面", r_unsup.json()["error"])

        with patch(
            "hydra_code.web.server._pick_directory_dialog",
            new=AsyncMock(return_value=("ok", str(self.other_dir))),
        ):
            r_preview = client.post("/api/workspace/browse", json={"apply": False})
        self.assertEqual(r_preview.status_code, 200)
        self.assertEqual(r_preview.json()["path"], str(self.other_dir))
        self.assertEqual(client.get("/api/state").json()["working_dir"], str(self.work_dir.resolve()))

        with patch(
            "hydra_code.web.server._pick_directory_dialog",
            new=AsyncMock(return_value=("ok", str(self.other_dir))),
        ):
            r_apply = client.post("/api/workspace/browse", json={"apply": True})
        self.assertEqual(r_apply.status_code, 200)
        self.assertTrue(r_apply.json()["ok"])
        self.assertEqual(r_apply.json()["state"]["working_dir"], str(self.other_dir.resolve()))

    def test_websocket_emits_live_stats_update_before_turn_complete(self):
        with patch.object(os, "environ", os.environ | {"HYDRA_WEB_TEST_KEY": "env-test-secret"}):
            cfg = Config(
                single_model_mode=True,
                default_work_mode="fast",
                auto_approve=True,
                models={
                    "mock-fast": ModelProfile(
                        name="mock-fast",
                        provider="openai",
                        api_key_ref="env:HYDRA_WEB_TEST_KEY",
                        base_url="https://example.com/v1",
                        model_name="mock-model",
                    )
                },
                role_configs={"fast": RoleConfig(role="fast", use_model="mock-fast")},
            )
            save_config(cfg)
            target = self.work_dir / "live.txt"
            target.write_text("v1\n", encoding="utf-8")

            fake_client = _FakeStreamClient([
                Message(
                    role=Role.ASSISTANT,
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc-live-1",
                            name="write_file",
                            arguments={"file_path": str(target), "content": "v2\n"},
                        )
                    ],
                    usage=TokenUsage(prompt_tokens=20, completion_tokens=8),
                ),
                Message(
                    role=Role.ASSISTANT,
                    content="完成更新。",
                    usage=TokenUsage(prompt_tokens=25, completion_tokens=5),
                ),
            ])
            with patch("hydra_code.orchestration.coordinator.create_client", return_value=fake_client):
                client, _ = self._make_client(cfg, auto_approve=True)
                self._login(client)
                pre_complete_stats: list[dict] = []
                seen_turn_start = False
                with client.websocket_connect(
                    self._ws_url(client),
                    headers={
                        "host": "127.0.0.1:8765",
                        "origin": "http://127.0.0.1:8765",
                    },
                ) as ws:
                    ws.receive_json()
                    ws.send_json({"type": "user_message", "content": "更新 @live.txt"})
                    while True:
                        ev = ws.receive_json()
                        if ev["type"] == "turn_start":
                            seen_turn_start = True
                        elif ev["type"] == "stats_update":
                            pre_complete_stats.append(ev)
                        elif ev["type"] == "turn_complete":
                            break

                self.assertTrue(seen_turn_start)
                self.assertGreaterEqual(len(pre_complete_stats), 2)
                self.assertTrue(any(ev["stats"]["total_tokens"] > 0 for ev in pre_complete_stats))
                self.assertTrue(any(ev["checkpoint_count"] == 1 for ev in pre_complete_stats))

    def test_cli_web_help_runs_without_config(self):
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["HOME"] = str(self.home_dir)
        env["USERPROFILE"] = str(self.home_dir)
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "hydra_code", "web", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("--no-browser", proc.stdout)
        self.assertIn("--port", proc.stdout)

    def test_static_workbench_assets_served(self):
        client, _ = self._make_client()
        index_resp = client.get("/")
        self.assertEqual(index_resp.status_code, 200)
        self.assertIn("no-store", index_resp.headers.get("cache-control", "").lower())
        self.assertIn("Hydra Code", index_resp.text)
        self.assertIn('data-theme="light"', index_resp.text)
        self.assertIn("/static/styles.css", index_resp.text)
        self.assertIn("/static/app.js", index_resp.text)
        for element_id in (
            "leftResizer",
            "toggleLeftSidebarBtn",
            "openSettingsBtn",
            "settingsModal",
            "permMenuBtn",
            "collabMenuBtn",
            "scrollBottomBtn",
            "workspaceContextBar",
            "workspacePillBtn",
            "workspacePath",
            "openWorkspaceBtn",
            "modalBrowseWorkspaceBtn",
            "rightResizer",
            "logPanel",
            "toggleLogPanelBtn",
            "logList",
        ):
            self.assertIn(f'id="{element_id}"', index_resp.text)
        for removed_id in ("planSendBtn",):
            self.assertNotIn(f'id="{removed_id}"', index_resp.text)

        styles_resp = client.get("/static/styles.css")
        self.assertEqual(styles_resp.status_code, 200)
        self.assertIn(".particle-orb", styles_resp.text)
        self.assertIn(".particle-dot-mini", styles_resp.text)
        self.assertIn(".md-table", styles_resp.text)
        self.assertIn(".table-wrap", styles_resp.text)
        for marker in (".monitor-card.is-collapsed", ".monitor-toggle-btn", ".monitor-compact-summary"):
            self.assertIn(marker, styles_resp.text)

        render_js_resp = client.get("/static/render.js")
        self.assertEqual(render_js_resp.status_code, 200)
        for marker in ("splitMarkdownBlocks", "renderMarkdownBlock"):
            self.assertIn(marker, render_js_resp.text)

        app_js_resp = client.get("/static/app.js")
        self.assertEqual(app_js_resp.status_code, 200)
        for marker in (
            "requestAnimationFrame",
            "stats_update",
            "/api/workspace/browse",
            "patchMarkdownContainer",
            "monitorCollapsed",
            "toggleMonitorBtn",
            "updateMonitorElapsedDom",
            "monitor-elapsed-text",
        ):
            self.assertIn(marker, app_js_resp.text)

        for path, expected_mime in (
            ("/static/styles.css", "text/css"),
            ("/static/render.js", "javascript"),
            ("/static/projection.js", "javascript"),
            ("/static/app.js", "javascript"),
        ):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 200, msg=path)
            self.assertIn(expected_mime, resp.headers.get("content-type", "").lower(), msg=path)
            self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")

    def test_four_permission_modes_enforcement_and_api(self):
        client, app = self._make_client()
        self._login(client)
        registry = app.state.workbench.session.coordinator.tool_registry
        wd = str(self.work_dir)

        # 默认 B 方案（review）：只读免确认，写入/命令/高危均需确认
        self.assertEqual(client.get("/api/state").json()["permission_mode"], "review")
        self.assertFalse(registry._needs_approval("read_file", "readonly", {"file_path": "main.py"}))
        self.assertTrue(registry._needs_approval("write_file", "standard", {"file_path": "main.py"}))
        self.assertTrue(registry._needs_approval("run_command", "standard", {"command": "pytest"}))
        self.assertTrue(registry._needs_approval("delete_file", "high", {"file_path": "main.py"}))

        # 自动模式：放行常规编辑与常用测试/构建命令，仍拦截未知命令、敏感读取与高危操作
        r_auto = client.put("/api/session/mode", json={"permission_mode": "auto"})
        self.assertEqual(r_auto.status_code, 200)
        self.assertEqual(r_auto.json()["state"]["permission_mode"], "auto")
        self.assertFalse(registry._needs_approval("write_file", "standard", {"file_path": "main.py"}, wd))
        self.assertFalse(registry._needs_approval("edit_file", "standard", {"file_path": "main.py"}, wd))
        self.assertFalse(registry._needs_approval("run_command", "standard", {"command": "pytest"}, wd))
        self.assertTrue(registry._needs_approval("run_command", "standard", {"command": "python custom_script.py"}, wd))
        self.assertTrue(registry._needs_approval("run_command", "high", {"command": "rm main.py"}, wd))
        self.assertFalse(registry._needs_approval("fetch_url", "standard", {"url": "https://example.com"}, wd))
        self.assertTrue(registry._needs_approval("read_file", "standard", {"file_path": ".env"}, wd))
        self.assertTrue(registry._needs_approval("delete_file", "high", {"file_path": "main.py"}, wd))
        self.assertTrue(registry._needs_approval("run_command", "high", {"command": "git reset --hard"}, wd))

        # 极速模式：全量免确认
        r_turbo = client.put("/api/session/mode", json={"permission_mode": "turbo"})
        self.assertEqual(r_turbo.status_code, 200)
        self.assertEqual(r_turbo.json()["state"]["permission_mode"], "turbo")
        self.assertFalse(registry._needs_approval("delete_file", "high", {"file_path": "main.py"}))
        self.assertFalse(registry._needs_approval("run_command", "standard", {"command": "pytest"}))

        # 规划模式：只读标志开启且关闭免确认
        r_plan = client.put("/api/session/mode", json={"permission_mode": "plan"})
        self.assertEqual(r_plan.status_code, 200)
        self.assertEqual(r_plan.json()["state"]["permission_mode"], "plan")
        self.assertTrue(registry.plan_mode)
        self.assertFalse(registry.auto_approve)
        self.assertEqual(app.state.workbench.last_non_plan_permission_mode, "turbo")
        self.assertTrue(wd)

        bad_mode = client.put("/api/session/mode", json={"permission_mode": "invalid"})
        self.assertEqual(bad_mode.status_code, 400)

    def test_storage_permission_error_returns_hint_and_rolls_back(self):
        client, _ = self._make_client()
        self._login(client)

        with patch(
            "hydra_code.web.server.credential_store.set_secret",
            side_effect=PermissionError(13, "Permission denied", "C:\\blocked\\.hydra-code-secrets.json.tmp"),
        ):
            r1 = client.post(
                "/api/models",
                json={
                    "name": "perm-fail-1",
                    "provider": "openai",
                    "base_url": "https://example.com/v1",
                    "model_name": "gpt-4o",
                    "api_key": "sk-test-permission-1234",
                },
            )
        self.assertEqual(r1.status_code, 400)
        self.assertIn("HYDRA_HOME", r1.json()["detail"])
        self.assertNotIn("sk-test-permission-1234", r1.text)
        self.assertEqual(client.get("/api/config").json()["models"], [])

        with patch(
            "hydra_code.web.server.save_config",
            side_effect=PermissionError(13, "Permission denied", "C:\\blocked\\.hydra-code.tmp"),
        ):
            r2 = client.post(
                "/api/models",
                json={
                    "name": "perm-fail-2",
                    "provider": "openai",
                    "base_url": "https://example.com/v1",
                    "model_name": "gpt-4o",
                    "api_key": "sk-test-rollback-5678",
                },
            )
        self.assertEqual(r2.status_code, 400)
        self.assertIn("HYDRA_HOME", r2.json()["detail"])
        self.assertEqual(client.get("/api/config").json()["models"], [])
        from hydra_code.credentials import credential_store

        self.assertIsNone(credential_store.get_secret("dpapi:perm-fail-2"))

    def test_powershell_51_syntax_rules_injected(self):
        from hydra_code.chat import ChatSession
        from hydra_code.tools.command_tools import RunCommandTool, get_shell_syntax_rules

        tool_def = RunCommandTool().get_definition()
        self.assertIn("PowerShell 5.1", tool_def.description)
        self.assertIn("$LASTEXITCODE", tool_def.description)
        cmd_desc = tool_def.parameters["properties"]["command"]["description"]
        self.assertIn("PowerShell 5.1", cmd_desc)
        self.assertIn("&&/||", cmd_desc)

        with patch("hydra_code.tools.command_tools.sys.platform", "win32"):
            rules = get_shell_syntax_rules()
        self.assertIn("Windows PowerShell 5.1", rules)
        self.assertIn("`&&`", rules)
        self.assertIn("`||`", rules)
        self.assertIn("$LASTEXITCODE", rules)

        session = ChatSession(
            config=Config(single_model_mode=True, default_work_mode="fast"),
            working_dir=str(self.work_dir),
            interactive=False,
        )
        sys_prompt = session.messages[0].content or ""
        self.assertIn("PowerShell 5.1", sys_prompt)
        self.assertIn("$LASTEXITCODE", sys_prompt)

    def test_reasoning_api_and_ws_and_hydra_message_label(self):
        client, app = self._make_client()
        self._login(client)

        bad_resp = client.post(
            "/api/models",
            json={
                "name": "bad-field",
                "provider": "openai",
                "base_url": "https://example.com/v1",
                "model_name": "m1",
                "reasoning_preset": "custom",
                "reasoning_field": "model",
            },
        )
        self.assertEqual(bad_resp.status_code, 400)

        create_resp = client.post(
            "/api/models",
            json={
                "name": "think-model",
                "provider": "openai",
                "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "model_name": "qwen3-coder",
                "api_key_ref": "env:DEMO_KEY",
                "reasoning_preset": "custom",
                "reasoning_effort": "medium",
                "reasoning_field": "extra_body",
                "reasoning_values": {"deep_24k": {"enable_thinking": True, "thinking_budget": 24576}},
            },
        )
        self.assertEqual(create_resp.status_code, 200)
        cfg_data = client.get("/api/config").json()
        self.assertIn("reasoning_presets", cfg_data)
        self.assertEqual(cfg_data["models"][0]["custom_levels"], ["deep_24k"])

        roles_resp = client.put(
            "/api/roles",
            json={
                "roles": {"fast": "think-model", "opus": "think-model"},
                "role_reasoning_efforts": {"fast": "off", "opus": "deep_24k"},
            },
        )
        self.assertEqual(roles_resp.status_code, 200)
        self.assertEqual(roles_resp.json()["config"]["roles"]["opus"]["reasoning_effort"], "deep_24k")

        # 兼容不带 role_reasoning_efforts 的旧请求体
        legacy_roles = client.put("/api/roles", json={"roles": {"fast": "think-model"}})
        self.assertEqual(legacy_roles.status_code, 200)
        self.assertEqual(legacy_roles.json()["config"]["roles"]["opus"]["reasoning_effort"], "deep_24k")

        settings_resp = client.put("/api/settings", json={"default_reasoning_effort": "xhigh"})
        self.assertEqual(settings_resp.status_code, 200)
        self.assertEqual(settings_resp.json()["config"]["settings"]["default_reasoning_effort"], "xhigh")

        mode_resp = client.put(
            "/api/session/mode",
            json={
                "reasoning_effort": "max",
                "role_reasoning_efforts": {"fast": "low"},
            },
        )
        self.assertEqual(mode_resp.status_code, 200)
        r_state = mode_resp.json()["state"]["reasoning"]
        self.assertEqual(r_state["session_effort"], "max")
        self.assertEqual(r_state["role_overrides"], {"fast": "low"})

        with client.websocket_connect(
            self._ws_url(client),
            headers={
                "host": "127.0.0.1:8765",
                "origin": "http://127.0.0.1:8765",
            },
        ) as ws:
            _ = ws.receive_json()
            ws.send_json({"type": "mode_switch", "reasoning_effort": "high", "role_reasoning_efforts": {"opus": "deep_24k"}})
            upd = ws.receive_json()
            self.assertEqual(upd["type"], "state_update")
            self.assertEqual(upd["state"]["reasoning"]["session_effort"], "high")
            self.assertEqual(upd["state"]["reasoning"]["role_overrides"]["opus"], "deep_24k")

            ws.send_json({"type": "mode_switch", "reset_reasoning": True})
            reset_ev = ws.receive_json()
            self.assertIsNone(reset_ev["state"]["reasoning"]["session_effort"])
            self.assertEqual(reset_ev["state"]["reasoning"]["role_overrides"], {})

        app_js = (Path(__file__).resolve().parents[1] / "hydra_code" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn('"助手"', app_js)
        self.assertIn('roleLabel = "hydra"', app_js)
        self.assertIsNotNone(app)

    def test_websocket_single_model_finalizes_todo_before_turn_complete(self):
        with patch.object(os, "environ", os.environ | {"HYDRA_WEB_TEST_KEY": "env-test-secret"}):
            cfg = Config(
                single_model_mode=True,
                default_work_mode="fast",
                auto_approve=True,
                models={
                    "mock-fast": ModelProfile(
                        name="mock-fast",
                        provider="openai",
                        api_key_ref="env:HYDRA_WEB_TEST_KEY",
                        base_url="https://example.com/v1",
                        model_name="mock-model",
                    )
                },
                role_configs={"fast": RoleConfig(role="fast", use_model="mock-fast")},
            )
            save_config(cfg)
            fake_client = _FakeStreamClient([
                Message(
                    role=Role.ASSISTANT,
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc-todo",
                            name="todo_write",
                            arguments={
                                "title": "任务清单",
                                "items": [
                                    {"id": "1", "content": "读取文件", "status": "completed"},
                                    {"id": "2", "content": "核对结果", "status": "in_progress"},
                                    {"id": "3", "content": "总结输出", "status": "pending"},
                                ],
                            },
                        )
                    ],
                    usage=TokenUsage(prompt_tokens=10, completion_tokens=5),
                ),
                Message(
                    role=Role.ASSISTANT,
                    content="已全部核验完成。",
                    usage=TokenUsage(prompt_tokens=12, completion_tokens=6),
                ),
            ])
            with patch("hydra_code.orchestration.coordinator.create_client", return_value=fake_client):
                client, _ = self._make_client(cfg, auto_approve=True)
                self._login(client)

                todo_events: list[dict] = []
                with client.websocket_connect(
                    self._ws_url(client),
                    headers={
                        "host": "127.0.0.1:8765",
                        "origin": "http://127.0.0.1:8765",
                    },
                ) as ws:
                    _ = ws.receive_json()
                    ws.send_json({"type": "user_message", "content": "执行检查"})
                    while True:
                        ev = ws.receive_json()
                        if ev["type"] == "todo_update":
                            todo_events.append(ev)
                        elif ev["type"] == "turn_complete":
                            break

                self.assertGreaterEqual(len(todo_events), 2)
                last_todo = todo_events[-1]
                self.assertEqual(last_todo["completed"], 3)
                self.assertEqual(last_todo["total"], 3)
                self.assertTrue(all(item["status"] == "completed" for item in last_todo["items"]))

    def test_websocket_plan_finalizes_todo_before_plan_ready_and_js_cleanup_hooks(self):
        with patch.object(os, "environ", os.environ | {"HYDRA_WEB_TEST_KEY": "env-test-secret"}):
            cfg = Config(
                single_model_mode=True,
                default_work_mode="fast",
                auto_approve=True,
                models={
                    "mock-fast": ModelProfile(
                        name="mock-fast",
                        provider="openai",
                        api_key_ref="env:HYDRA_WEB_TEST_KEY",
                        base_url="https://example.com/v1",
                        model_name="mock-model",
                    )
                },
                role_configs={"fast": RoleConfig(role="fast", use_model="mock-fast")},
            )
            save_config(cfg)
            fake_client = _FakeStreamClient([
                Message(
                    role=Role.ASSISTANT,
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc-plan-todo",
                            name="todo_write",
                            arguments={
                                "title": "规划清单",
                                "items": [
                                    {"id": "1", "content": "调研代码", "status": "completed"},
                                    {"id": "2", "content": "整理方案", "status": "in_progress"},
                                ],
                            },
                        )
                    ],
                ),
                Message(role=Role.ASSISTANT, content="## 执行方案\n1. 修改模块"),
            ])
            with patch("hydra_code.orchestration.coordinator.create_client", return_value=fake_client):
                client, _ = self._make_client(cfg, auto_approve=True)
                self._login(client)
                todo_events: list[dict] = []
                saw_plan_ready = False
                with client.websocket_connect(
                    self._ws_url(client),
                    headers={
                        "host": "127.0.0.1:8765",
                        "origin": "http://127.0.0.1:8765",
                    },
                ) as ws:
                    _ = ws.receive_json()
                    ws.send_json({"type": "plan_request", "content": "规划任务"})
                    while True:
                        ev = ws.receive_json()
                        if ev["type"] == "todo_update" and not saw_plan_ready:
                            todo_events.append(ev)
                        elif ev["type"] == "plan_ready":
                            saw_plan_ready = True
                        elif ev["type"] == "plan_confirm_request":
                            ws.send_json({
                                "type": "plan_response",
                                "request_id": ev["request_id"],
                                "action": "cancel",
                                "text": "",
                            })
                        elif ev["type"] == "turn_complete":
                            break

                self.assertTrue(saw_plan_ready)
                self.assertGreaterEqual(len(todo_events), 2)
                last_todo = todo_events[-1]
                self.assertEqual(last_todo["completed"], 2)
                self.assertEqual(last_todo["total"], 2)

        app_js = (Path(__file__).resolve().parents[1] / "hydra_code" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        for token in (
            "runningToolPills",
            "finalizeRunningToolPills",
            "expirePendingInteractionCards",
            "markTodoInProgressFailed",
        ):
            self.assertIn(token, app_js)
        self.assertNotIn('ev.type === "cancelled" &&', app_js)

    def test_session_pin_order_persistence_and_retention(self):
        client, _ = self._make_client()
        self._login(client)
        payload = {
            "working_dir": str(self.work_dir),
            "messages": [{"role": "user", "content": "保留这条会话"}],
        }
        old = session_store.save_session("older", payload)
        os.utime(old, (1700000000, 1700000000))
        original = old.read_bytes(), old.stat().st_mtime_ns
        recent = session_store.save_session("recent", payload)
        os.utime(recent, (1700000001, 1700000001))
        url = "/api/sessions/older/pin"
        for _ in range(2):
            self.assertTrue(client.put(url, json={"pinned": True}).json()["pinned"])
        self.assertEqual((old.read_bytes(), old.stat().st_mtime_ns), original)
        first = client.get("/api/sessions?limit=1").json()["sessions"]
        self.assertEqual([item["session_id"] for item in first], ["older"])
        self.assertTrue(first[0]["pinned"])
        self.assertEqual(session_store.load_session(working_dir=str(self.work_dir))["session_id"], "recent")

        session_store.save_session("older", payload)
        os.utime(old, (1700000000, 1700000000))
        for index in range(1, session_store.MAX_SAVED_SESSIONS):
            session_store.save_session(f"recent-{index}", payload)
        items = client.get("/api/sessions?limit=0").json()["sessions"]
        self.assertEqual(len(items), session_store.MAX_SAVED_SESSIONS + 1)
        self.assertEqual(items[0]["session_id"], "older")
        self.assertTrue(items[0]["pinned"])
        restored = client.post("/api/sessions/older/resume", json={})
        self.assertEqual(restored.json()["state"]["session_id"], "older")
        self.assertFalse(client.put(url, json={"pinned": False}).json()["pinned"])
        items = client.get("/api/sessions?limit=0").json()["sessions"]
        self.assertEqual(items[-1]["session_id"], "older")
        self.assertFalse(items[-1]["pinned"])
        session_store.save_session("newest", payload)
        self.assertFalse(old.exists())

    def test_session_actions_require_auth_exact_id_and_explicit_scope(self):
        client, app = self._make_client()
        path = session_store.save_session("other-01", {"working_dir": str(self.other_dir)})
        url = "/api/sessions/other-01"
        self.assertEqual(client.put(f"{url}/pin", json={"pinned": True}).status_code, 401)
        self.assertEqual(client.delete(url).status_code, 401)
        self._login(client)
        current = app.state.workbench.session.session_id
        self.assertEqual(client.put(f"{url}/pin", json={"pinned": True}).status_code, 404)
        self.assertEqual(client.delete(url).status_code, 404)
        for ref in ("other", "1", "other-01.json"):
            wrong = f"/api/sessions/{ref}"
            self.assertEqual(client.put(f"{wrong}/pin?include_all=true", json={"pinned": True}).status_code, 404)
            self.assertEqual(client.delete(f"{wrong}?include_all=true").status_code, 404)
        self.assertTrue(path.exists())
        self.assertFalse(path.with_suffix(".pin").exists())
        with client, client.websocket_connect(
            self._ws_url(client), headers={"host": "127.0.0.1:8765"}
        ) as ws:
            self.assertEqual(ws.receive_json()["type"], "connected")
            pin = client.put(f"{url}/pin?include_all=true", json={"pinned": True})
            self.assertEqual(pin.status_code, 200)
            self.assertEqual(ws.receive_json(), {"type": "sessions_changed", "session_id": "other-01"})
            self.assertTrue(client.get("/api/sessions?all=true").json()["sessions"][0]["pinned"])
            self.assertEqual(client.delete(f"{url}?include_all=true").status_code, 200)
            self.assertEqual(ws.receive_json()["type"], "sessions_changed")
        self.assertFalse(path.exists())
        self.assertFalse(path.with_suffix(".pin").exists())
        self.assertEqual(app.state.workbench.session.session_id, current)

    def test_session_actions_reject_mismatched_archive_and_linked_paths(self):
        client, _ = self._make_client()
        self._login(client)
        path = session_store.save_session("original", {"working_dir": str(self.work_dir)})
        duplicate = path.with_name("duplicate.json")
        duplicate.write_bytes(path.read_bytes())
        result = client.get("/api/sessions").json()
        self.assertEqual(result["corrupted"], ["duplicate.json"])
        self.assertEqual(client.delete("/api/sessions/duplicate").status_code, 404)
        for linked in (path.parent, path, path.with_suffix(".pin")):
            with patch.object(session_store, "is_reparse_or_symlink", side_effect=lambda p: p == linked):
                url = "/api/sessions/original"
                self.assertEqual(client.put(f"{url}/pin", json={"pinned": True}).status_code, 403)
                self.assertEqual(client.delete(url).status_code, 403)
        self.assertTrue(path.is_file())
        self.assertTrue(duplicate.is_file())

    def test_delete_active_session_resets_only_after_success(self):
        client, app = self._make_client()
        self._login(client)
        state = app.state.workbench
        session = state.session
        original_id = session.session_id
        session.messages.append(Message(role=Role.USER, content="当前会话"))
        path = session.save_to_store()
        url = f"/api/sessions/{original_id}"
        with patch.object(state, "is_running", return_value=True):
            self.assertEqual(client.delete(url).status_code, 409)
        with patch.object(session_store, "delete_session", side_effect=PermissionError):
            self.assertEqual(client.delete(url).status_code, 403)
        self.assertTrue(path.is_file())
        self.assertEqual(state.session.session_id, original_id)
        self.assertEqual(state.session.messages[-1].content, "当前会话")
        with client, client.websocket_connect(
            self._ws_url(client), headers={"host": "127.0.0.1:8765"}
        ) as ws:
            self.assertEqual(ws.receive_json()["type"], "connected")
            result = client.delete(url)
            self.assertEqual(result.status_code, 200)
            fresh = result.json()["state"]
            self.assertNotEqual(fresh["session_id"], original_id)
            self.assertEqual(fresh["messages"], [])
            self.assertEqual(ws.receive_json()["state"]["session_id"], fresh["session_id"])
            self.assertEqual(client.delete(url).status_code, 404)
            self.assertEqual(client.get("/api/sessions").json()["sessions"], [])
        self.assertFalse(path.exists())

    def test_session_preview_strips_attached_context_and_plan_prompt(self):
        session_store.save_session(
            "s-attach",
            {
                "working_dir": str(self.work_dir),
                "mode": "auto",
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            "帮我分析 @secret.py\n\n"
                            "<attached_context>\n"
                            '<file path="secret.py">\nTOP_SECRET = 1\n</file>\n'
                            "</attached_context>"
                        ),
                    }
                ],
            },
        )
        session_store.save_session(
            "s-plan",
            {
                "working_dir": str(self.work_dir),
                "mode": "auto",
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            "实现导出功能\n\n"
                            "请严格按以下已批准方案执行并完成验证：\n"
                            "## 方案\n1. 修改 export.py"
                        ),
                    }
                ],
            },
        )
        items, corrupted = session_store.list_sessions_with_report(working_dir=str(self.work_dir))
        self.assertEqual(corrupted, [])
        by_id = {item["session_id"]: item for item in items}
        self.assertEqual(by_id["s-attach"]["preview"], "帮我分析 @secret.py")
        self.assertNotIn("attached_context", by_id["s-attach"]["preview"])
        self.assertEqual(by_id["s-plan"]["preview"], "实现导出功能")
        self.assertNotIn("已批准方案", by_id["s-plan"]["preview"])

    def test_websocket_concurrent_tools_emit_distinct_call_ids(self):
        (self.work_dir / "alpha.txt").write_text("alpha", encoding="utf-8")
        (self.work_dir / "beta.txt").write_text("beta", encoding="utf-8")
        with patch.object(os, "environ", os.environ | {"HYDRA_WEB_TEST_KEY": "env-test-secret"}):
            cfg = Config(
                single_model_mode=True,
                default_work_mode="fast",
                auto_approve=True,
                models={
                    "mock-fast": ModelProfile(
                        name="mock-fast",
                        provider="openai",
                        api_key_ref="env:HYDRA_WEB_TEST_KEY",
                        base_url="https://example.com/v1",
                        model_name="mock-model",
                    )
                },
                role_configs={"fast": RoleConfig(role="fast", use_model="mock-fast")},
            )
            save_config(cfg)
            fake_client = _FakeStreamClient([
                Message(
                    role=Role.ASSISTANT,
                    content="",
                    tool_calls=[
                        ToolCall(id="call-alpha", name="read_file", arguments={"file_path": "alpha.txt"}),
                        ToolCall(id="call-beta", name="read_file", arguments={"file_path": "beta.txt"}),
                    ],
                ),
                Message(role=Role.ASSISTANT, content="读取完成。"),
            ])
            with patch("hydra_code.orchestration.coordinator.create_client", return_value=fake_client):
                client, _ = self._make_client(cfg, auto_approve=True)
                self._login(client)
                starts: list[dict] = []
                results: list[dict] = []
                with client.websocket_connect(
                    self._ws_url(client),
                    headers={
                        "host": "127.0.0.1:8765",
                        "origin": "http://127.0.0.1:8765",
                    },
                ) as ws:
                    _ = ws.receive_json()
                    ws.send_json({"type": "user_message", "content": "同时读取两个文件"})
                    while True:
                        ev = ws.receive_json()
                        if ev["type"] == "tool_start":
                            starts.append(ev)
                        elif ev["type"] == "tool_result":
                            results.append(ev)
                        elif ev["type"] == "turn_complete":
                            break

                self.assertEqual({e["call_id"] for e in starts}, {"call-alpha", "call-beta"})
                self.assertEqual({e["call_id"] for e in results}, {"call-alpha", "call-beta"})
                self.assertEqual({e["target"] for e in starts}, {"alpha.txt", "beta.txt"})

    def test_tool_success_persists_without_leaking_to_api_payload(self):
        from hydra_code.tools.base import ToolResult

        ok_msg = ToolResult(success=True, output="Error: simulated line inside log").to_message("id-ok")
        fail_msg = ToolResult(success=False, output="", error="boom").to_message("id-fail")
        self.assertIs(ok_msg.tool_success, True)
        self.assertIs(fail_msg.tool_success, False)
        self.assertNotIn("tool_success", ok_msg.to_dict())
        self.assertNotIn("tool_success", fail_msg.to_dict())

        ok_ser = session_store.serialize_message(ok_msg)
        fail_ser = session_store.serialize_message(fail_msg)
        self.assertIs(ok_ser["tool_success"], True)
        self.assertIs(fail_ser["tool_success"], False)

        session_store.save_session(
            "s-tool-status",
            {
                "working_dir": str(self.work_dir),
                "mode": "fast",
                "messages": [ok_ser, fail_ser],
            },
        )
        loaded = session_store.load_session("s-tool-status", working_dir=str(self.work_dir))
        self.assertIsNotNone(loaded)
        self.assertIs(session_store.deserialize_message(loaded["messages"][0]).tool_success, True)
        self.assertIs(session_store.deserialize_message(loaded["messages"][1]).tool_success, False)

        # 非布尔 tool_success 应被判定为损坏会话
        bad_path = session_store.get_sessions_dir() / "s-bad-tool-flag.json"
        bad_path.write_text(
            json.dumps({
                "session_id": "s-bad-tool-flag",
                "working_dir": str(self.work_dir),
                "messages": [{"role": "tool", "tool_call_id": "x", "content": "ok", "tool_success": "yes"}],
            }),
            encoding="utf-8",
        )
        _, corrupted = session_store.list_sessions_with_report(working_dir=str(self.work_dir))
        self.assertIn("s-bad-tool-flag.json", corrupted)

    def test_cross_tab_broadcasts_running_state_and_cancels_globally(self):
        import asyncio

        class _SlowCancelClient:
            async def chat_stream(self, **_kwargs):
                await asyncio.sleep(10)
                return Message(role=Role.ASSISTANT, content="done")

            async def aclose(self):
                return None

        async def _run_dual_ws(app, ticket1: str, ticket2: str):
            class _Conn:
                def __init__(self):
                    self.inbox: asyncio.Queue[dict] = asyncio.Queue()
                    self.outbox: asyncio.Queue[dict] = asyncio.Queue()

                async def receive(self) -> dict:
                    return await self.inbox.get()

                async def send(self, msg: dict) -> None:
                    await self.outbox.put(msg)

                async def send_json(self, data: dict) -> None:
                    await self.inbox.put({"type": "websocket.receive", "text": json.dumps(data)})

                async def receive_json(self) -> dict:
                    while True:
                        msg = await asyncio.wait_for(self.outbox.get(), timeout=5)
                        if msg["type"] == "websocket.send":
                            return json.loads(msg["text"])
                        if msg["type"] == "websocket.close":
                            raise AssertionError(f"unexpected ws close: {msg}")

                async def disconnect(self) -> None:
                    await self.inbox.put({"type": "websocket.disconnect", "code": 1000})

            def _scope(ticket: str):
                return {
                    "type": "websocket",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "scheme": "ws",
                    "path": "/ws/session",
                    "raw_path": b"/ws/session",
                    "query_string": f"ticket={ticket}".encode("utf-8"),
                    "headers": [
                        (b"host", b"127.0.0.1:8765"),
                        (b"origin", b"http://127.0.0.1:8765"),
                    ],
                }

            c1, c2 = _Conn(), _Conn()
            await c1.inbox.put({"type": "websocket.connect"})
            await c2.inbox.put({"type": "websocket.connect"})
            t1 = asyncio.create_task(app(_scope(ticket1), c1.receive, c1.send))
            t2 = asyncio.create_task(app(_scope(ticket2), c2.receive, c2.send))
            try:
                self.assertEqual((await c1.receive_json())["type"], "connected")
                self.assertEqual((await c2.receive_json())["type"], "connected")

                async def _recv_non_log(conn):
                    while True:
                        ev = await conn.receive_json()
                        if ev["type"] != "log_entry":
                            return ev

                await c1.send_json({"type": "user_message", "content": "长任务"})
                ev2_run = await _recv_non_log(c2)
                self.assertEqual(ev2_run["type"], "state_update")
                self.assertTrue(ev2_run["state"]["running"])
                self.assertTrue(ev2_run["state"].get("session_key"))

                await c2.send_json({"type": "mode_switch", "permission_mode": "auto"})
                ev2_mode = await _recv_non_log(c2)
                self.assertEqual(ev2_mode["type"], "state_update")
                self.assertEqual(ev2_mode.get("reason"), "mode_switch")

                await c2.send_json({"type": "cancel"})
                ev2_idle = await _recv_non_log(c2)
                self.assertEqual(ev2_idle["type"], "state_update")
                self.assertFalse(ev2_idle["state"]["running"])

                saw_cancelled = False
                saw_complete = False
                while not saw_complete:
                    ev1 = await c1.receive_json()
                    if ev1["type"] == "cancelled":
                        saw_cancelled = True
                    elif ev1["type"] == "turn_complete":
                        saw_complete = True
                        self.assertTrue(ev1.get("session_key"))
                self.assertTrue(saw_cancelled)

                # /api/compact 成功后应向连接的标签页广播最新 state_update
                state_obj = app.state.workbench
                async def _fake_compact(_focus=""):
                    state_obj.session.messages.append(Message(role=Role.USER, content="摘要内容"))
                    return True, "已压缩"

                with patch.object(state_obj.session, "compact_conversation", side_effect=_fake_compact):
                    resp = client.post("/api/compact", json={"focus": ""})
                    self.assertEqual(resp.status_code, 200)
                    self.assertTrue(resp.json()["ok"])
                    self.assertTrue(resp.json()["state"].get("session_key"))
                ev2_compact = await _recv_non_log(c2)
                self.assertEqual(ev2_compact["type"], "state_update")
                self.assertEqual(ev2_compact["state"]["session_key"], resp.json()["state"]["session_key"])
            finally:
                await c1.disconnect()
                await c2.disconnect()
                await asyncio.gather(t1, t2, return_exceptions=True)

        with patch.object(os, "environ", os.environ | {"HYDRA_WEB_TEST_KEY": "env-test-secret"}):
            cfg = Config(
                single_model_mode=True,
                default_work_mode="fast",
                auto_approve=True,
                models={
                    "mock-fast": ModelProfile(
                        name="mock-fast",
                        provider="openai",
                        api_key_ref="env:HYDRA_WEB_TEST_KEY",
                        base_url="https://example.com/v1",
                        model_name="mock-model",
                    )
                },
                role_configs={"fast": RoleConfig(role="fast", use_model="mock-fast")},
            )
            save_config(cfg)
            with patch("hydra_code.orchestration.coordinator.create_client", return_value=_SlowCancelClient()):
                client, app = self._make_client(cfg, auto_approve=True)
                self._login(client)
                ticket1 = client.post("/api/auth/ws-ticket").json()["ticket"]
                ticket2 = client.post("/api/auth/ws-ticket").json()["ticket"]
                asyncio.run(_run_dual_ws(app, ticket1, ticket2))

    def test_logs_endpoints_and_websocket_log_stream_and_monitor_merge(self):
        from hydra_code.ui import emit_runtime_log

        with patch.object(os, "environ", os.environ | {"HYDRA_WEB_TEST_KEY": "env-test-secret"}):
            cfg = Config(
                single_model_mode=True,
                default_work_mode="fast",
                auto_approve=True,
                models={
                    "mock-fast": ModelProfile(
                        name="mock-fast",
                        provider="openai",
                        api_key_ref="env:HYDRA_WEB_TEST_KEY",
                        base_url="https://example.com/v1",
                        model_name="mock-model",
                    )
                },
                role_configs={"fast": RoleConfig(role="fast", use_model="mock-fast")},
            )
            save_config(cfg)
            fake_client = _FakeStreamClient([
                Message(role=Role.ASSISTANT, content="ok", usage=TokenUsage(prompt_tokens=3, completion_tokens=2))
            ])
            with patch("hydra_code.orchestration.coordinator.create_client", return_value=fake_client):
                client, app = self._make_client(cfg, auto_approve=True)
                self._login(client)
                seen_logs: list[dict] = []
                with client.websocket_connect(
                    self._ws_url(client),
                    headers={
                        "host": "127.0.0.1:8765",
                        "origin": "http://127.0.0.1:8765",
                    },
                ) as ws:
                    ws.receive_json()
                    ws.send_json({"type": "user_message", "content": "hi"})
                    while True:
                        ev = ws.receive_json()
                        if ev["type"] == "log_entry":
                            seen_logs.append(ev["entry"])
                        elif ev["type"] == "turn_complete":
                            break

                self.assertTrue(len(seen_logs) >= 1)
                self.assertTrue(all("id" in entry and "ts" in entry for entry in seen_logs))

                # 直接触发一条带详情的 error 日志并验证 /api/logs 与 DELETE /api/logs
                app.state.workbench.record_log({
                    "ts": 1.0,
                    "level": "error",
                    "category": "worker",
                    "role": "pro",
                    "task_id": "task_1",
                    "message": "调用异常：boom",
                    "detail": "full trace detail",
                })
                logs_resp = client.get("/api/logs?limit=50")
                self.assertEqual(logs_resp.status_code, 200)
                items = logs_resp.json()["logs"]
                self.assertTrue(any(i.get("detail") == "full trace detail" for i in items))

                clear_resp = client.delete("/api/logs")
                self.assertEqual(clear_resp.status_code, 200)
                self.assertEqual(client.get("/api/logs").json()["logs"], [])

                with patch.object(app.state.workbench.active_adapter, "emit_log") if app.state.workbench.active_adapter else patch("hydra_code.ui.ui.emit_log"):
                    emit_runtime_log("safe")

