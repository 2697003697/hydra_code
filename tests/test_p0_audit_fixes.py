"""v2.4.0 审计 10 项 P0 缺陷回归测试。"""

import os
import shutil
import subprocess
import sys
import types
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from hydra_code import stats
from hydra_code.clients.base import ToolCall
from hydra_code.clients.openai_compatible import OpenAICompatibleClient
from hydra_code.config import Config, ModelProfile, save_config
from hydra_code.credentials import CredentialStore, get_secrets_path, is_dpapi_available
from hydra_code.orchestration.coordinator import DynamicCoordinator
from hydra_code.orchestration.leader import _paths_conflict
from hydra_code.orchestration.parallel import ParallelCollaborator
from hydra_code.orchestration.roles import ModelRole
from hydra_code.orchestration.utils import is_within_target_files
from hydra_code.tools import CopyFileTool, DeleteFileTool, MoveFileTool, ToolRegistry
from hydra_code.tools.command_guard import (
    _is_path_outside_workspace,
    assess_command_risk,
    is_auto_safe_command,
    preview_command_impact,
)
from hydra_code.tools.network_tools import _is_blocked_ip, _is_safe_url
from hydra_code.web.server import create_app


def _init_git_repo(root: Path) -> None:
    kwargs = {"cwd": str(root), "check": True, "capture_output": True, "text": True}
    subprocess.run(["git", "init"], **kwargs)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], **kwargs)
    subprocess.run(["git", "config", "user.name", "Dev"], **kwargs)
    (root / "tracked.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.py"], **kwargs)
    subprocess.run(["git", "commit", "-m", "initial"], **kwargs)


class CommandGuardP0AuditTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_git_clean_preview_never_deletes_untracked_files(self):
        _init_git_repo(self.root)
        untracked = self.root / "keep_me.txt"
        untracked.write_text("important", encoding="utf-8")

        for cmd in ("git clean --forc", "git clean -n --no-dry-run -f"):
            level, _ = assess_command_risk(cmd, str(self.root))
            self.assertEqual(level, "high", f"expected high for {cmd}")

        details, preview = preview_command_impact("git clean -fd --no-dry-run --forc", str(self.root))
        self.assertTrue(untracked.exists(), "git clean preview must never delete untracked files")
        self.assertTrue(any("git clean -n" in line for line in details))
        self.assertTrue(any("keep_me.txt" in text for text, _ in preview))

        skipped, _ = preview_command_impact("git -c clean.requireForce=false clean -f", str(self.root))
        self.assertTrue(untracked.exists())
        self.assertTrue(any("全局选项" in line for line in skipped))

    def test_parser_bypasses_and_auto_whitelist_hardening(self):
        with patch("hydra_code.tools.command_guard.sys.platform", "win32"):
            win_cmd = "pytest -k 'a & del /f secret.txt & rem '"
            self.assertEqual(assess_command_risk(win_cmd, str(self.root))[0], "high")
            self.assertFalse(is_auto_safe_command(win_cmd, str(self.root)))

        for bypass in (
            "pytest { ; rm -rf .",
            "pytest `./evil.sh`",
            'pytest "`./evil.sh`"',
            "git switch -f main",
            "$env:PYTHONPATH=evil; python -m unittest",
            "pylint --init-hook='import os; os.system(\"id\")' app.py",
            "python -m pylint --load-plugins=evil app.py",
            "go test -exec evil ./...",
            "go env -w GOPROXY=http://evil",
            "node --test -e 'require(\"fs\").rmSync(\"a\")'",
            "make --eval='test:;rm -rf .' test",
            "git fetch --upload-pack=evil origin",
            "git branch -Df main",
        ):
            self.assertFalse(is_auto_safe_command(bypass, str(self.root)), f"should reject auto-safe: {bypass}")

        for high_cmd in (
            "FOO=bar rm -rf /",
            "env -S 'rm -rf /'",
            "cmd /cdel a.txt",
            "cmd /r del a.txt",
            "powershell /e AAA=",
            "powershell -Exec Bypass -Command 'Remove-Item foo'",
            "bash -c -- 'rm -rf /'",
            "su -c 'rm -rf /'",
            "xargs -p rm -rf",
            'runas /user:Admin "del secret.txt"',
            "git branch -Df main",
            "git branch --delete --force main",
            "git checkout .",
            "git push -uf origin main",
            "git switch -f main",
            "python -uc \"import shutil; shutil.rmtree('src')\"",
            "node --eval=\"require('fs').rmSync('dist')\"",
            "echo hi >& /etc/passwd",
        ):
            self.assertEqual(assess_command_risk(high_cmd, str(self.root))[0], "high", f"expected high: {high_cmd}")

        self.assertTrue(_is_path_outside_workspace("/*", str(self.root)))
        self.assertTrue(_is_path_outside_workspace(r"C:\*", str(self.root)))
        self.assertTrue(_is_path_outside_workspace("D:secret.txt", str(self.root)))


class WebErrorAndConfigConcurrencyTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "project"
        self.root.mkdir()
        home = Path(tmp.name).resolve() / "home"
        old = os.environ.get("HYDRA_HOME")
        os.environ["HYDRA_HOME"] = str(home)
        if old is None:
            self.addCleanup(os.environ.pop, "HYDRA_HOME", None)
        else:
            self.addCleanup(os.environ.__setitem__, "HYDRA_HOME", old)
        stats.reset_session_stats()
        self.addCleanup(stats.reset_session_stats)

        self.cfg = Config(single_model_mode=True, default_work_mode="fast", max_tokens=4096)
        self.cfg.models["sample"] = ModelProfile(
            name="sample",
            provider="openai",
            base_url="https://example.test",
            model_name="initial",
        )
        save_config(self.cfg)
        app = create_app(config=self.cfg, working_dir=self.root, bootstrap_token="p0-test")
        self.state = app.state.workbench
        self.client = TestClient(app, base_url="http://127.0.0.1:8765")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        auth = self.client.post("/api/auth/bootstrap", json={"token": "p0-test"})
        auth.raise_for_status()
        self.client.headers["Authorization"] = f"Bearer {auth.json()['session_token']}"

    def test_single_model_turn_error_is_emitted_over_websocket(self):
        async def fake_process(_content: str):
            self.state.session.last_error = "上游 API 返回 401"
            self.state.session.last_response = ""

        ticket = self.client.post("/api/auth/ws-ticket").json()["ticket"]
        headers = {
            "host": "127.0.0.1:8765",
            "origin": "http://127.0.0.1:8765",
        }
        with (
            patch.object(self.state.session, "process_message", side_effect=fake_process),
            patch.object(self.state.session, "save_to_store", return_value=None),
            self.client.websocket_connect(f"/ws/session?ticket={ticket}", headers=headers) as ws,
        ):
            ws.receive_json()
            ws.send_json({"type": "user_message", "content": "hi"})
            events = []
            while True:
                ev = ws.receive_json()
                events.append(ev)
                if ev["type"] == "turn_complete":
                    break
        error_events = [ev for ev in events if ev["type"] == "error"]
        self.assertTrue(error_events, f"expected error event in {events}")
        self.assertIn("401", error_events[0]["message"])

    def test_config_mutations_return_409_while_turn_running(self):
        with patch.object(self.state, "is_running", return_value=True):
            self.assertEqual(self.client.put("/api/settings", json={"temperature": 0.2}).status_code, 409)
            self.assertEqual(self.client.put("/api/roles", json={"roles": {"fast": "sample"}}).status_code, 409)
            self.assertEqual(
                self.client.post(
                    "/api/models",
                    json={"name": "m2", "model_name": "x", "base_url": "https://example.test"},
                ).status_code,
                409,
            )


class DpapiCorruptionSafetyTests(TestCase):
    @skipUnless(sys.platform == "win32" and is_dpapi_available(), "requires Windows DPAPI")
    def test_corrupt_or_locked_dpapi_store_never_wipes_existing_secrets(self):
        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            store = CredentialStore()
            store.set_secret("existing", "sk-keep-me-123456", backend="dpapi")
            secrets_file = get_secrets_path()
            secrets_file.write_text("{corrupt json", encoding="utf-8")

            with self.assertRaises(RuntimeError):
                store.set_secret("new_model", "sk-new-999999", backend="dpapi")
            with self.assertRaises(RuntimeError):
                store.delete_secret("dpapi:existing")
            self.assertEqual(secrets_file.read_text(encoding="utf-8"), "{corrupt json")

            valid_payload = '{"version":1,"backend":"dpapi","secrets":{"existing":"abc"}}'
            secrets_file.write_text(valid_payload, encoding="utf-8")
            with patch.object(Path, "read_text", side_effect=PermissionError("locked")):
                with self.assertRaises(PermissionError):
                    store.set_secret("other", "sk-other-888888", backend="dpapi")
            self.assertEqual(secrets_file.read_text(encoding="utf-8"), valid_payload)


class NetworkAndOrchestrationP0Tests(IsolatedAsyncioTestCase):
    def test_ssrf_blocks_cgnat_and_alibaba_imds(self):
        for blocked in ("100.100.100.200", "100.64.0.1", "100.127.255.254", "::ffff:100.100.100.200"):
            self.assertTrue(_is_blocked_ip(blocked), f"expected blocked: {blocked}")
        self.assertFalse(_is_safe_url("http://100.100.100.200/latest/meta-data/"))
        self.assertFalse(_is_blocked_ip("93.184.216.34"))
        self.assertTrue(_is_safe_url("https://93.184.216.34/"))

    def test_parallel_path_normalization_consistency(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            abs_a = str(root / "src" / "a.py")
            self.assertTrue(_paths_conflict(["src/sub/../a.py"], ["src/a.py"], working_dir=root))
            self.assertTrue(_paths_conflict(["src/.."], ["other.py"], working_dir=root))
            self.assertTrue(_paths_conflict([abs_a], ["src/a.py"], working_dir=root))
            self.assertFalse(is_within_target_files("secret.py", ["/"], working_dir=root))
            self.assertTrue(is_within_target_files("src/a.py", [abs_a], working_dir=root))
            self.assertFalse(is_within_target_files("secret.py", ["/"]))

    def test_parallel_preload_helper_files_skips_sensitive_files(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".env").write_text("SECRET=123456", encoding="utf-8")
            (root / "normal.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            registry = ToolRegistry(auto_approve=False)
            registry.permission_mode = "auto"
            collab = ParallelCollaborator({}, registry, str(root))
            loaded = collab._preload_helper_files([".env", "normal.py"])
            self.assertNotIn("SECRET=123456", loaded)
            self.assertNotIn(".env", loaded)
            self.assertIn("normal.py", loaded)
            self.assertIn("def ok():", loaded)

    async def test_reload_agents_keeps_existing_agents_on_failure(self):
        with TemporaryDirectory() as td:
            cfg = Config()
            cfg.models["m1"] = ModelProfile(
                name="m1",
                provider="openai",
                api_key_ref="env:HYDRA_P0_TEST_KEY",
                base_url="https://example.test",
                model_name="m1",
            )
            cfg.role_configs["fast"].use_model = "m1"
            cfg.role_configs["pro"].use_model = "m1"
            with patch.object(os, "environ", os.environ | {"HYDRA_P0_TEST_KEY": "dummy-key"}):
                coord = DynamicCoordinator(cfg, td, interactive=False)
                original_fast = coord.agents[ModelRole.FAST]
                calls = {"n": 0}

                def flaky_client(*args, **kwargs):
                    calls["n"] += 1
                    if calls["n"] == 2:
                        raise RuntimeError("boom")
                    return types.SimpleNamespace(aclose=AsyncMock())

                with patch("hydra_code.orchestration.coordinator.create_client", side_effect=flaky_client):
                    with self.assertRaises(RuntimeError):
                        coord.reload_agents()
                self.assertIs(coord.agents[ModelRole.FAST], original_fast)
                await coord.aclose()


class SymlinkSafetyP0Tests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base_tmp = Path(tmp.name).resolve()
        self.root = self.base_tmp / "workspace"
        self.root.mkdir()
        self.outside = self.base_tmp / "outside.txt"
        self.outside.write_text("secret-outside", encoding="utf-8")

    async def test_delete_and_move_preserve_symlink_leaf(self):
        real_dir = self.root / "real_dir"
        real_dir.mkdir()
        (real_dir / "keep.txt").write_text("keep", encoding="utf-8")
        link_path = self.root / "link_dir"
        orig_is_symlink = Path.is_symlink
        orig_resolve = Path.resolve

        def fake_is_symlink(p: Path) -> bool:
            if p == link_path:
                return True
            return orig_is_symlink(p)

        def fake_resolve(p: Path, strict: bool = False) -> Path:
            if p == link_path:
                return real_dir
            return orig_resolve(p, strict=strict)

        unlinked: list[Path] = []
        moved: list[tuple[str, str]] = []
        with (
            patch.object(Path, "is_symlink", fake_is_symlink),
            patch.object(Path, "resolve", fake_resolve),
            patch.object(Path, "unlink", lambda p, missing_ok=False: unlinked.append(p)),
            patch.object(shutil, "rmtree", side_effect=AssertionError("must not rmtree target")),
        ):
            res = await DeleteFileTool().execute({"file_path": "link_dir"}, str(self.root))
        self.assertTrue(res.success, res.error)
        self.assertEqual(unlinked, [link_path])

        with (
            patch.object(Path, "is_symlink", fake_is_symlink),
            patch.object(Path, "resolve", fake_resolve),
            patch.object(shutil, "move", side_effect=lambda s, d: moved.append((s, d))),
        ):
            mv_res = await MoveFileTool().execute({"source": "link_dir", "destination": "renamed_link"}, str(self.root))
        self.assertTrue(mv_res.success, mv_res.error)
        self.assertEqual(moved, [(str(link_path), str(self.root / "renamed_link"))])

    async def test_copy_directory_blocks_two_hop_escape_cycle_and_self_copy(self):
        src = self.root / "src"
        other = self.root / "other"
        src.mkdir()
        other.mkdir()
        sub = src / "sub"
        sub.mkdir()
        self_res = await CopyFileTool().execute({"source": "src", "destination": "src/sub/copy"}, str(self.root))
        self.assertFalse(self_res.success)
        self.assertIn("into itself", self_res.error)

        link_to_other = src / "link_to_other"
        link_to_outside = other / "escape.txt"
        orig_is_symlink = Path.is_symlink
        orig_resolve = Path.resolve
        orig_iterdir = Path.iterdir

        def fake_iterdir(p: Path):
            if p == src:
                return iter([link_to_other])
            if p == other:
                return iter([link_to_outside])
            return orig_iterdir(p)

        def fake_is_symlink(p: Path) -> bool:
            if p in (link_to_other, link_to_outside):
                return True
            return orig_is_symlink(p)

        def fake_resolve(p: Path, strict: bool = False) -> Path:
            if p == link_to_other:
                return other
            if p == link_to_outside:
                return self.outside
            return orig_resolve(p, strict=strict)

        with (
            patch.object(Path, "iterdir", fake_iterdir),
            patch.object(Path, "is_symlink", fake_is_symlink),
            patch.object(Path, "resolve", fake_resolve),
        ):
            res = await CopyFileTool().execute({"source": "src", "destination": "copied"}, str(self.root))
        self.assertFalse(res.success)
        self.assertIn("symlink outside working directory", res.error)

        loop_link = src / "loop"
        with (
            patch.object(Path, "iterdir", lambda p: iter([loop_link]) if p == src else orig_iterdir(p)),
            patch.object(Path, "is_symlink", lambda p: True if p == loop_link else orig_is_symlink(p)),
            patch.object(Path, "resolve", lambda p, strict=False: src if p == loop_link else orig_resolve(p, strict=strict)),
        ):
            cycle_res = await CopyFileTool().execute({"source": "src", "destination": "copied2"}, str(self.root))
        self.assertFalse(cycle_res.success)
        self.assertIn("cyclic symlink", cycle_res.error)


class StreamingToolCallAssemblyTests(IsolatedAsyncioTestCase):
    async def _run_stream(self, chunks):
        client = OpenAICompatibleClient(
            api_key="dummy",
            base_url="https://example.test/v1",
            model_name="test-model",
            enable_reasoning=False,
        )
        self.addAsyncCleanup(client.aclose)

        async def fake_iter():
            for ch in chunks:
                yield ch

        with patch.object(client, "_create_with_retry", new=AsyncMock(return_value=fake_iter())):
            return await client.chat_stream(messages=[])

    @staticmethod
    def _chunk(index, call_id, name=None, args=None):
        fn = types.SimpleNamespace(name=name, arguments=args)
        tc = types.SimpleNamespace(index=index, id=call_id, function=fn)
        delta = types.SimpleNamespace(content=None, reasoning_content=None, tool_calls=[tc])
        choice = types.SimpleNamespace(delta=delta)
        return types.SimpleNamespace(choices=[choice], usage=None)

    async def test_delayed_index_binds_to_incomplete_call_and_orders_results(self):
        message = await self._run_stream([
            self._chunk(None, "later", "read_", '{"path":'),
            self._chunk(0, "first", "list_dir", '{"path":"src"}'),
            self._chunk(1, "later", "file", '"src/a.py"}'),
        ])
        self.assertEqual(
            [(tc.id, tc.name, tc.arguments, tc.parse_error) for tc in message.tool_calls],
            [("first", "list_dir", {"path": "src"}, None),
             ("later", "read_file", {"path": "src/a.py"}, None)],
        )

    async def test_index_only_continuations_use_unindexed_calls_in_order(self):
        message = await self._run_stream([
            self._chunk(None, "a", "read_file", '{"path":'),
            self._chunk(None, "b", "read_file", '{"path":'),
            self._chunk(1, None, args='"b.py"}'),
            self._chunk(0, None, args='"a.py"}'),
        ])
        self.assertEqual(
            [(tc.id, tc.arguments, tc.parse_error) for tc in message.tool_calls],
            [("a", {"path": "a.py"}, None), ("b", {"path": "b.py"}, None)],
        )

    async def test_interleaved_calls_share_index_without_losing_fragments(self):
        message = await self._run_stream([
            self._chunk(0, "a", "read_file", '{"path":'),
            self._chunk(0, "b", "read_file", '{"path":'),
            self._chunk(0, "a", args='"a'),
            self._chunk(None, None, args='.py"}'),
            self._chunk(0, "b", args='"b.py"}'),
        ])
        self.assertEqual(
            [(tc.id, tc.arguments, tc.parse_error) for tc in message.tool_calls],
            [("a", {"path": "a.py"}, None), ("b", {"path": "b.py"}, None)],
        )

    async def test_distinct_indexes_reusing_id_keep_separate_arguments(self):
        message = await self._run_stream([
            self._chunk(0, "dup", "read_file", '{"path":'),
            self._chunk(1, "dup", "read_file", '{"path":'),
            self._chunk(1, None, args='"b.py"}'),
            self._chunk(0, "dup", args='"a.py"}'),
        ])
        self.assertEqual([tc.arguments for tc in message.tool_calls], [{"path": "a.py"}, {"path": "b.py"}])
        self.assertEqual(len({tc.id for tc in message.tool_calls}), 2)

    async def test_index_zero_collision_interleaved_none_fragmented_name_and_blank_id(self):
        msg_collision = await self._run_stream([
            self._chunk(0, "call_a", "read_file", '{"file_path":"a.py"}'),
            self._chunk(0, "call_b", "read_file", '{"file_path":"b.py"}'),
        ])
        self.assertEqual(len(msg_collision.tool_calls), 2)
        self.assertEqual([tc.id for tc in msg_collision.tool_calls], ["call_a", "call_b"])
        self.assertEqual([tc.arguments["file_path"] for tc in msg_collision.tool_calls], ["a.py", "b.py"])

        msg_interleaved = await self._run_stream([
            self._chunk(None, "c1", "read_", '{"path":'),
            self._chunk(None, "c2", "list_dir", '{"path":"src"}'),
            self._chunk(None, "c1", "file", '"a.py"}'),
        ])
        self.assertEqual(len(msg_interleaved.tool_calls), 2)
        self.assertEqual(msg_interleaved.tool_calls[0].name, "read_file")
        self.assertEqual(msg_interleaved.tool_calls[0].arguments, {"path": "a.py"})
        self.assertEqual(msg_interleaved.tool_calls[1].name, "list_dir")
        self.assertEqual(msg_interleaved.tool_calls[1].arguments, {"path": "src"})

        msg_blank = await self._run_stream([
            self._chunk(0, "   ", "read_file", '{"file_path":"c.py"}'),
        ])
        self.assertEqual(len(msg_blank.tool_calls), 1)
        self.assertTrue(msg_blank.tool_calls[0].id.strip())
