"""安全审计报告 9 项发现及 Windows 重解析点/目录联接边界的回归测试。"""

import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hydra_code import session_store
from hydra_code.clients.base import ToolCall
from hydra_code.clients.openai_compatible import OpenAICompatibleClient, create_client
from hydra_code.config import Config, ModelProfile, load_config, save_config
from hydra_code.security import (
    is_reparse_or_symlink,
    resolve_trusted_executable,
    verify_windows_private_sddl,
)
from hydra_code.tools import CopyFileTool, RunCommandTool, SearchCodebaseTool, SearchFilesTool, ToolRegistry
from hydra_code.tools.checkpoints import CheckpointManager
from hydra_code.tools.codebase_tools import MAX_REGEX_PATTERN_CHARS
from hydra_code.tools.command_guard import is_readonly_command, resolve_readonly_command
from hydra_code.web.server import WebAuthManager, _run_dir_dialog_sync, create_app


def _fake_junction_stat(orig_lstat, target_path: Path):
    target_norm = os.path.normcase(str(target_path))

    def _wrapped(path, *args, **kwargs):
        st = orig_lstat(path, *args, **kwargs)
        if os.path.normcase(str(path)) == target_norm:
            return SimpleNamespace(
                st_mode=st.st_mode,
                st_dev=st.st_dev,
                st_ino=st.st_ino,
                st_size=st.st_size,
                st_reparse_tag=0xA0000003,
                st_file_attributes=0x0400 | 0x0010,
            )
        return st

    return _wrapped


class FolderPickerIsolationTests(unittest.TestCase):
    def test_picker_uses_isolated_mode_trusted_cwd_and_sanitized_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            untrusted = Path(tmp) / "checkout"
            untrusted.mkdir()
            (untrusted / "tkinter.py").write_text("raise RuntimeError('hijacked')\n", encoding="utf-8")

            captured = {}

            def _fake_run(cmd, **kwargs):
                captured["cmd"] = list(cmd)
                captured["kwargs"] = dict(kwargs)
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

            old_cwd = os.getcwd()
            env_patch = {
                **os.environ,
                "PYTHONPATH": str(untrusted),
                "PYTHONHOME": str(untrusted),
                "PYTHONSTARTUP": str(untrusted / "startup.py"),
            }
            try:
                os.chdir(untrusted)
                with (
                    patch.dict(os.environ, env_patch, clear=True),
                    patch("hydra_code.web.server.subprocess.run", side_effect=_fake_run),
                ):
                    status, _ = _run_dir_dialog_sync(str(untrusted))
            finally:
                os.chdir(old_cwd)

            self.assertEqual(status, "cancelled")
            cmd = captured["cmd"]
            kwargs = captured["kwargs"]
            self.assertIn("-I", cmd)
            self.assertIn("-B", cmd)
            self.assertNotEqual(
                os.path.normcase(str(Path(kwargs["cwd"]).resolve())),
                os.path.normcase(str(untrusted.resolve())),
            )
            for key in kwargs["env"]:
                self.assertFalse(key.upper().startswith("PYTHON"), f"unexpected env var leaked: {key}")

    def test_isolated_child_ignores_checkout_shadow_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            untrusted = Path(tmp) / "checkout"
            untrusted.mkdir()
            (untrusted / "tkinter.py").write_text("raise SystemExit(99)\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", "import sys; print(sys.flags.isolated)"],
                cwd=str(untrusted),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "1")


class ReadonlyCommandExecutableBindingTests(unittest.IsolatedAsyncioTestCase):
    def test_explicit_paths_and_script_extensions_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            for cmd in (
                "./git status",
                r".\hostname.bat",
                r"C:\Windows\System32\hostname.exe",
                "git.exe status",
                "hostname.bat",
                "whoami.cmd",
            ):
                self.assertIsNone(resolve_readonly_command(cmd, str(ws)), msg=cmd)
                self.assertFalse(is_readonly_command(cmd, str(ws)), msg=cmd)

    def test_workspace_shadow_executable_never_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            for name in ("git.exe", "git.bat", "hostname.exe", "hostname.bat"):
                (ws / name).write_text("echo fake", encoding="utf-8")

            with patch.dict(os.environ, {"PATH": f".{os.pathsep}{ws}{os.pathsep}{os.environ.get('PATH', '')}"}):
                argv = resolve_readonly_command("git status", str(ws))
                if argv is not None:
                    resolved = Path(argv[0]).resolve()
                    self.assertNotIn(ws, resolved.parents)
                    self.assertNotEqual(resolved.parent, ws)

    async def test_readonly_command_executes_verified_binary_without_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            fake_bin = Path(tmp) / "trusted" / "hostname.exe"
            fake_bin.parent.mkdir(parents=True)
            fake_bin.write_text("bin", encoding="utf-8")

            fake_proc = MagicMock()
            fake_proc.pid = 1234
            fake_proc.returncode = 0
            fake_proc.stdout = None
            fake_proc.stderr = None
            fake_proc.communicate = AsyncMock(return_value=(b"workstation\n", b""))

            registry = ToolRegistry(auto_approve=False, auto_approve_readonly=True, interactive=False)
            registry.register(RunCommandTool())
            with (
                patch("hydra_code.tools.command_guard.resolve_trusted_executable", return_value=fake_bin),
                patch("hydra_code.tools.command_tools.asyncio.create_subprocess_exec", AsyncMock(return_value=fake_proc)) as mock_exec,
                patch("hydra_code.tools.command_tools.asyncio.create_subprocess_shell") as mock_shell,
            ):
                res = await registry.execute(
                    ToolCall("ro-1", "run_command", {"command": "hostname"}),
                    str(ws),
                    role="fast",
                )

            self.assertTrue(res.success)
            mock_exec.assert_awaited_once()
            self.assertEqual(mock_exec.call_args.args, (str(fake_bin),))
            mock_shell.assert_not_called()

    async def test_unresolved_readonly_executable_requires_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            registry = ToolRegistry(auto_approve=False, auto_approve_readonly=True, interactive=False)
            registry.register(RunCommandTool())
            with patch("hydra_code.tools.command_guard.resolve_trusted_executable", return_value=None):
                res = await registry.execute(
                    ToolCall("ro-2", "run_command", {"command": "hostname"}),
                    str(ws),
                    role="fast",
                )
            self.assertFalse(res.success)
            self.assertIn("非交互模式禁止执行", res.error or "")


class WorkbenchOriginAuthTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home_dir = Path(self._tmp.name) / "home"
        self.work_dir = Path(self._tmp.name) / "proj"
        self.home_dir.mkdir()
        self.work_dir.mkdir()
        self._env_patch = patch.dict(os.environ, {"HYDRA_HOME": str(self.home_dir)})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_cookie_ignored_no_set_cookie_ticket_one_time_and_logout_revokes(self):
        app = create_app(config=Config(), working_dir=self.work_dir, bootstrap_token="boot-tok-1")
        client = TestClient(app, base_url="http://127.0.0.1:8765")

        r_idx = client.get("/")
        self.assertEqual(r_idx.status_code, 200)
        self.assertNotIn("set-cookie", {k.lower() for k in r_idx.headers})
        self.assertEqual(r_idx.headers.get("referrer-policy"), "no-referrer")

        r_boot = client.post("/api/auth/bootstrap", json={"token": "boot-tok-1"})
        self.assertEqual(r_boot.status_code, 200)
        self.assertNotIn("set-cookie", {k.lower() for k in r_boot.headers})
        token = r_boot.json()["session_token"]

        # 仅携带同名 Cookie 不得通过认证
        r_cookie_only = client.get("/api/config", headers={"Cookie": f"hydra_web_session={token}"})
        self.assertEqual(r_cookie_only.status_code, 401)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect(
                "/ws/session",
                headers={
                    "host": "127.0.0.1:8765",
                    "origin": "http://127.0.0.1:8765",
                    "cookie": f"hydra_web_session={token}",
                },
            ):
                pass
        self.assertEqual(ctx.exception.code, 4401)

        client.headers["Authorization"] = f"Bearer {token}"
        self.assertEqual(client.get("/api/config").status_code, 200)

        t_resp = client.post("/api/auth/ws-ticket")
        self.assertEqual(t_resp.status_code, 200)
        ticket = t_resp.json()["ticket"]
        with client.websocket_connect(
            f"/ws/session?ticket={ticket}",
            headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        ) as ws:
            self.assertEqual(ws.receive_json()["type"], "connected")

        # 票据只能消费一次
        with self.assertRaises(WebSocketDisconnect) as ctx2:
            with client.websocket_connect(
                f"/ws/session?ticket={ticket}",
                headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
            ):
                pass
        self.assertEqual(ctx2.exception.code, 4401)

        logout_ticket = client.post("/api/auth/ws-ticket").json()["ticket"]
        r_logout = client.post("/api/auth/logout")
        self.assertEqual(r_logout.status_code, 200)
        self.assertEqual(client.get("/api/config").status_code, 401)
        with self.assertRaises(WebSocketDisconnect) as ctx3:
            with client.websocket_connect(
                f"/ws/session?ticket={logout_ticket}",
                headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
            ):
                pass
        self.assertEqual(ctx3.exception.code, 4401)

    def test_session_and_ticket_expiration(self):
        auth = WebAuthManager(
            bootstrap_token="tok-exp",
            session_idle_ttl=1.0,
            session_max_ttl=2.0,
            ws_ticket_ttl=1.0,
        )
        base_t = 100.0
        with patch("hydra_code.web.server.time.monotonic", return_value=base_t):
            session_token, _ = auth.redeem_bootstrap_token("tok-exp")
            ticket, _ = auth.issue_ws_ticket(session_token)
            self.assertTrue(auth.validate_session(session_token))
        with patch("hydra_code.web.server.time.monotonic", return_value=base_t + 1.1):
            self.assertIsNone(auth.redeem_ws_ticket(ticket))
            self.assertFalse(auth.validate_session(session_token))


class CodeSearchTrustAndBudgetTests(unittest.IsolatedAsyncioTestCase):
    def test_trusted_rg_lookup_excludes_workspace_and_relative_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve() / "repo"
            ws.mkdir()
            (ws / "rg.exe").write_text("evil", encoding="utf-8")
            (ws / "rg.bat").write_text("evil", encoding="utf-8")

            with patch.dict(os.environ, {"PATH": f".{os.pathsep}{ws}"}):
                self.assertIsNone(resolve_trusted_executable("rg", working_dir=str(ws), win_exts=(".exe", ".com")))

    async def test_python_regex_fallback_enforces_budget_and_pattern_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            (ws / "slow.txt").write_text("a" * 38 + "!\n", encoding="utf-8")
            tool = SearchCodebaseTool()

            too_long = await tool.execute({"pattern": "a" * (MAX_REGEX_PATTERN_CHARS + 1), "path": "."}, str(ws))
            self.assertFalse(too_long.success)
            self.assertIn("过长", too_long.error or "")

            started = time.monotonic()
            with (
                patch("hydra_code.tools.codebase_tools._find_trusted_rg", return_value=None),
                patch("hydra_code.tools.codebase_tools.PYTHON_SEARCH_TIMEOUT_SECONDS", 0.35),
            ):
                res = await tool.execute({"pattern": r"^(a|aa)+$", "path": "."}, str(ws))
            elapsed = time.monotonic() - started
            self.assertFalse(res.success)
            self.assertIn("超时", res.error or "")
            self.assertLess(elapsed, 3.0)

            with patch("hydra_code.tools.codebase_tools._find_trusted_rg", return_value=None):
                ok_lit = await tool.execute({"pattern": "aaa!", "path": "."}, str(ws))
                ok_reg = await tool.execute({"pattern": r"a{3}!", "path": "."}, str(ws))
            self.assertTrue(ok_lit.success)
            self.assertIn("slow.txt", ok_lit.output)
            self.assertTrue(ok_reg.success)
            self.assertIn("slow.txt", ok_reg.output)


class CopyAndJunctionContainmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_copy_file_into_dir_blocks_reparse_destination_and_allows_normal_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            ext = root / "ext"
            ws.mkdir()
            ext.mkdir()
            outside = ext / "secret.txt"
            outside.write_text("keep-safe", encoding="utf-8")
            src = ws / "payload.txt"
            src.write_text("overwrite", encoding="utf-8")
            dst_dir = ws / "sub"
            dst_dir.mkdir()
            dst_child = dst_dir / "payload.txt"
            dst_child.write_text("orig", encoding="utf-8")

            registry = ToolRegistry(auto_approve=True)
            registry.register(CopyFileTool())
            orig_lstat = os.lstat

            with patch("hydra_code.security.os.lstat", side_effect=_fake_junction_stat(orig_lstat, dst_child)):
                res = await registry.execute(
                    ToolCall("cp-bad", "copy_file", {"source": str(src), "destination": str(dst_dir)}),
                    str(ws),
                    role="fast",
                )
            self.assertFalse(res.success)
            self.assertIn("Path traversal denied", res.error or "")
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep-safe")
            self.assertEqual(dst_child.read_text(encoding="utf-8"), "orig")

            registry.begin_turn("normal copy")
            res_ok = await registry.execute(
                ToolCall("cp-ok", "copy_file", {"source": str(src), "destination": str(dst_dir)}),
                str(ws),
                role="fast",
            )
            self.assertTrue(res_ok.success)
            self.assertEqual(dst_child.read_text(encoding="utf-8"), "overwrite")
            ok_undo, _ = registry.checkpoints.undo(1)
            self.assertTrue(ok_undo)
            self.assertEqual(dst_child.read_text(encoding="utf-8"), "orig")

    async def test_windows_junction_blocked_in_copytree_and_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            ext = root / "ext"
            ws.mkdir()
            ext.mkdir()
            (ext / "secret.py").write_text("SECRET_NEEDLE = 1\n", encoding="utf-8")
            src_dir = ws / "src_dir"
            src_dir.mkdir()
            junc = src_dir / "junc"
            junc.mkdir()
            (ws / "normal.py").write_text("NORMAL_NEEDLE = 1\n", encoding="utf-8")

            orig_lstat = os.lstat
            orig_resolve = Path.resolve

            def _fake_resolve(self_path, *args, **kwargs):
                if os.path.normcase(str(self_path)) == os.path.normcase(str(junc)):
                    return ext
                return orig_resolve(self_path, *args, **kwargs)

            with (
                patch("hydra_code.security.os.lstat", side_effect=_fake_junction_stat(orig_lstat, junc)),
                patch.object(Path, "resolve", _fake_resolve),
            ):
                self.assertTrue(is_reparse_or_symlink(junc))

                cp_res = await CopyFileTool().execute(
                    {"source": str(src_dir), "destination": str(ws / "copied")},
                    str(ws),
                )
                self.assertFalse(cp_res.success)
                self.assertIn("Path traversal denied", cp_res.error or "")

                sf_res = await SearchFilesTool().execute({"pattern": "*.py", "path": "."}, str(ws))
                self.assertTrue(sf_res.success)
                self.assertNotIn("secret.py", sf_res.output)
                self.assertIn("normal.py", sf_res.output)

                with patch("hydra_code.tools.codebase_tools._find_trusted_rg", return_value=None):
                    sc_res = await SearchCodebaseTool().execute({"pattern": "SECRET_NEEDLE", "path": "."}, str(ws))
                self.assertTrue(sc_res.success)
                self.assertNotIn("SECRET_NEEDLE", sc_res.output)


class SessionAclTests(unittest.TestCase):
    def test_verify_windows_private_sddl_rules(self):
        user_sid = "S-1-5-21-100-200-300-1001"
        self.assertTrue(
            verify_windows_private_sddl(
                f"O:{user_sid}D:P(A;OICI;FA;;;{user_sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)",
                user_sid,
            )[0]
        )
        self.assertTrue(
            verify_windows_private_sddl(
                f"O:{user_sid}D:(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIID;FA;;;OW)",
                user_sid,
            )[0]
        )
        for bad_sddl in (
            f"O:{user_sid}D:(A;OICI;FA;;;{user_sid})(A;OICI;FR;;;WD)",
            f"O:{user_sid}D:(A;OICI;FA;;;{user_sid})(A;OICI;FR;;;BU)",
            f"O:{user_sid}D:(A;OICI;FA;;;{user_sid})(A;OICI;FR;;;AU)",
            f"O:{user_sid}D:(A;OICI;FA;;;S-1-5-21-100-200-300-9999)",
            f"O:{user_sid}D:NO_ACCESS_CONTROL",
            f"O:S-1-5-21-100-200-300-9999D:P(A;OICI;FA;;;{user_sid})",
        ):
            ok, reason = verify_windows_private_sddl(bad_sddl, user_sid)
            self.assertFalse(ok, msg=bad_sddl)
            self.assertTrue(reason)

    def test_save_session_fails_closed_when_acl_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            home_dir = Path(tmp) / "shared_home"
            home_dir.mkdir()
            with patch.dict(os.environ, {"HYDRA_HOME": str(home_dir)}):
                with patch(
                    "hydra_code.session_store.ensure_private_permissions",
                    side_effect=PermissionError("acl too permissive"),
                ):
                    with self.assertRaises(PermissionError):
                        session_store.save_session("s-priv", {"messages": [{"role": "user", "content": "secret"}]})
                sessions_dir = session_store.get_sessions_dir()
                self.assertEqual(list(sessions_dir.glob("*.json")), [])

                saved = session_store.save_session("s-ok", {"messages": [{"role": "user", "content": "hello"}]})
                self.assertTrue(saved.is_file())


class ProviderTransportSecurityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home_dir = Path(self._tmp.name) / "home"
        self.work_dir = Path(self._tmp.name) / "proj"
        self.home_dir.mkdir()
        self.work_dir.mkdir()
        self._env_patch = patch.dict(os.environ, {"HYDRA_HOME": str(self.home_dir)})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_remote_http_rejected_by_default_and_loopback_or_opt_in_allowed(self):
        with self.assertRaises(ValueError):
            OpenAICompatibleClient("sk-test", "http://api.example.com/v1", "gpt-4o")
        with self.assertRaises(ValueError):
            create_client("sk-test", "http://10.0.0.5:8080/v1", "local-llm")

        for loop_url in (
            "http://127.0.0.1:11434/v1",
            "http://localhost:8000/v1",
            "http://[::1]:8000/v1",
        ):
            client = create_client("sk-local", loop_url, "ollama")
            self.assertEqual(client.base_url, loop_url)

        opt_in = create_client("sk-lan", "http://10.0.0.5:8080/v1", "lan-llm", allow_insecure_http=True)
        self.assertTrue(opt_in.allow_insecure_http)

        app = create_app(config=Config(), working_dir=self.work_dir, bootstrap_token="tok-http")
        tc = TestClient(app, base_url="http://127.0.0.1:8765")
        tok = tc.post("/api/auth/bootstrap", json={"token": "tok-http"}).json()["session_token"]
        tc.headers["Authorization"] = f"Bearer {tok}"

        r_bad = tc.post(
            "/api/models",
            json={
                "name": "remote-http",
                "provider": "openai",
                "base_url": "http://api.example.com/v1",
                "model_name": "m1",
            },
        )
        self.assertEqual(r_bad.status_code, 400)

        r_loop = tc.post(
            "/api/models",
            json={
                "name": "loop-http",
                "provider": "openai",
                "base_url": "http://127.0.0.1:11434/v1",
                "model_name": "qwen2.5",
            },
        )
        self.assertEqual(r_loop.status_code, 200)

        r_opt = tc.post(
            "/api/models",
            json={
                "name": "lan-http",
                "provider": "openai",
                "base_url": "http://10.0.0.5:8080/v1",
                "model_name": "vllm",
                "allow_insecure_http": True,
            },
        )
        self.assertEqual(r_opt.status_code, 200)
        self.assertTrue(r_opt.json()["model"]["allow_insecure_http"])

        r_disable = tc.put("/api/models/lan-http", json={"allow_insecure_http": False})
        self.assertEqual(r_disable.status_code, 400)

        # YAML 持久化与重新加载保留 allow_insecure_http
        cfg = Config(
            models={
                "lan": ModelProfile(
                    name="lan",
                    provider="openai",
                    base_url="http://10.0.0.5:8080/v1",
                    model_name="vllm",
                    allow_insecure_http=True,
                )
            }
        )
        save_config(cfg)
        self.assertTrue(load_config().models["lan"].allow_insecure_http)


class CheckpointReparentingTests(unittest.TestCase):
    def test_diff_and_undo_reject_reparse_parent_even_with_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            ext = root / "ext"
            ws.mkdir()
            ext.mkdir()
            sub = ws / "sub"
            sub.mkdir()
            target = sub / "note.txt"
            target.write_text("before", encoding="utf-8")

            cp = CheckpointManager()
            cp.begin_turn("edit note")
            captured = cp.capture_before("write_file", {"file_path": str(target)}, str(ws))
            target.write_text("after", encoding="utf-8")
            cp.mark_mutated(captured)

            orig_lstat = os.lstat
            with patch("hydra_code.security.os.lstat", side_effect=_fake_junction_stat(orig_lstat, sub)):
                diff_items = cp.get_latest_diff(str(ws))
                self.assertEqual(diff_items[0][1], "skipped")

                ok_norm, logs_norm = cp.undo(1, force=False)
                self.assertFalse(ok_norm)
                self.assertIn("父目录已变更或越出工作区边界", "\n".join(logs_norm))

                ok_force, logs_force = cp.undo(1, force=True)
                self.assertFalse(ok_force)
                self.assertIn("父目录已变更或越出工作区边界", "\n".join(logs_force))

            self.assertEqual(cp.checkpoint_count, 1)
            self.assertEqual(target.read_text(encoding="utf-8"), "after")

    def test_undo_detects_replaced_parent_dir_when_leaf_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            ws.mkdir()
            sub = ws / "sub"
            sub.mkdir()
            target = sub / "deleted.txt"
            target.write_text("orig", encoding="utf-8")

            cp = CheckpointManager()
            cp.begin_turn("delete note")
            captured = cp.capture_before("delete_file", {"file_path": str(target)}, str(ws))
            target.unlink()
            cp.mark_mutated(captured)

            # 将 sub 替换为同名的全新目录，此时叶节点仍不存在（DiskState == {}）
            moved = root / "old_sub"
            sub.rename(moved)
            sub.mkdir()

            ok, logs = cp.undo(1, force=False)
            self.assertFalse(ok)
            self.assertIn("外部修改", "\n".join(logs))
            self.assertFalse(target.exists())
            self.assertEqual(cp.checkpoint_count, 1)
