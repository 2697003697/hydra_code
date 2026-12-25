"""针对回滚冲突保护、原子会话存储、越界符号链接防护与 Git 忽略/扫描的离线测试。"""

import json
import subprocess
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from rich.console import Console

from hydra_code import cli, session_store
from hydra_code.codebase import context as ctx_module
from hydra_code.codebase.ignore import GitIgnoreMatcher, list_git_workspace_files
from hydra_code.codebase.mentions import expand_at_mentions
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
        test_console = Console(file=buf, force_terminal=False, color_system=None)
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
