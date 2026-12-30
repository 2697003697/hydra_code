"""多轮目录操作、隔离回收和大文件覆盖的回归测试。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from hydra_code.clients.base import ToolCall
from hydra_code.tools import ToolRegistry, get_default_tools
from hydra_code.tools.checkpoints import MAX_DIR_SNAPSHOT_FILES, MAX_SNAPSHOT_FILE_BYTES

LARGE_TEXT = (b"x" * 1023 + b"\n") * (MAX_SNAPSHOT_FILE_BYTES // 1024 + 1)


class CheckpointSequenceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tools = ToolRegistry(auto_approve=True)
        self.addAsyncCleanup(self.tools.aclose)
        for tool in get_default_tools():
            self.tools.register(tool)
        self.cp = self.tools.checkpoints
        self.tools.begin_turn()

    async def call(self, name, **kwargs):
        return await self.tools.execute(ToolCall("test", name, kwargs), str(self.root), "fast")

    async def ok(self, name, **kwargs):
        result = await self.call(name, **kwargs)
        self.assertTrue(result.success, result.error)

    async def move_and_edit_large_tree(self, *, large_child=False):
        source = self.root / "old"
        source.mkdir()
        for n in range(MAX_DIR_SNAPSHOT_FILES + 1):
            (source / f"{n}.txt").write_text(f"orig-{n}", encoding="utf-8")
        (source / "pkg").mkdir()
        (source / "pkg" / "data").write_bytes(LARGE_TEXT if large_child else b"payload")
        originals = {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}
        await self.ok("move_file", source="old", destination="new")
        await self.ok("read_file", file_path="new/0.txt")
        await self.ok("edit_file", file_path="new/0.txt", old_content="orig-0", new_content="modified")
        return originals

    def assert_tree_restored(self, originals):
        source = self.root / "old"
        actual = {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}
        self.assertEqual(actual.keys(), originals.keys())
        for name, content in originals.items():
            self.assertEqual(actual[name], content, str(name))
        self.assertFalse((self.root / "new").exists())
        self.assertEqual(self.cp.checkpoint_count, 0)

    async def test_sibling_write_after_move_does_not_absorb_manual_edit(self):
        originals = await self.move_and_edit_large_tree()
        target = self.root / "new" / "0.txt"
        target.write_bytes(b"manual")
        await self.ok("write_file", file_path="new/extra.txt", content="generated")
        self.assertFalse(self.cp.undo()[0])
        self.assertEqual(target.read_bytes(), b"manual")
        self.assertEqual(self.cp.checkpoint_count, 1)
        target.write_bytes(b"modified")
        self.assertTrue(self.cp.undo()[0])
        self.assert_tree_restored(originals)

    async def test_move_edit_and_quarantine_tree_restores_children_in_place(self):
        originals = await self.move_and_edit_large_tree()
        await self.ok("delete_file", file_path="new/pkg")
        await self.ok("write_file", file_path="new/generated.txt", content="generated")
        await self.ok("delete_file", file_path="new")
        with patch("hydra_code.tools.checkpoints._atomic_write_bytes_under_root", side_effect=OSError("busy")):
            self.assertFalse(self.cp.undo()[0])
        self.assertFalse((self.root / "new").exists())
        self.assertEqual(self.cp.checkpoint_count, 1)
        ok, logs = self.cp.undo()
        self.assertTrue(ok, logs)
        self.assert_tree_restored(originals)

    async def test_recreated_destination_does_not_overwrite_quarantined_tree(self):
        originals = await self.move_and_edit_large_tree()
        await self.ok("delete_file", file_path="new")
        await self.ok("write_file", file_path="new/1.txt", content="different tree")
        self.assertTrue(self.cp.undo()[0])
        self.assert_tree_restored(originals)

    async def test_large_child_moved_out_before_parent_delete_returns_inside_original_tree(self):
        originals = await self.move_and_edit_large_tree(large_child=True)
        await self.ok("move_file", source="new/pkg/data", destination="outside.bin")
        await self.ok("delete_file", file_path="new")
        ok, logs = self.cp.undo()
        self.assertTrue(ok, logs)
        self.assert_tree_restored(originals)
        self.assertFalse((self.root / "outside.bin").exists())

    async def test_nested_large_move_failure_preserves_parent_for_retry(self):
        originals = await self.move_and_edit_large_tree(large_child=True)
        await self.ok("move_file", source="new/pkg/data", destination="new/renamed.bin")
        await self.ok("delete_file", file_path="new")
        with patch("hydra_code.tools.checkpoints.shutil.move", side_effect=OSError("busy")):
            self.assertFalse(self.cp.undo()[0])
        self.assertFalse((self.root / "new").exists())
        self.assertFalse((self.root / "old").exists())
        self.assertEqual(self.cp.checkpoint_count, 1)
        ok, logs = self.cp.undo()
        self.assertTrue(ok, logs)
        self.assert_tree_restored(originals)

    async def test_new_child_does_not_hide_external_sibling_across_turns(self):
        await self.ok("create_directory", directory_path="pkg")
        sibling = self.root / "pkg" / "manual.txt"
        sibling.write_bytes(b"mine")
        await self.ok("write_file", file_path="pkg/a.py", content="first")
        self.assertFalse(self.cp.undo()[0])
        self.tools.begin_turn()
        await self.ok("write_file", file_path="pkg/b.py", content="second")
        self.assertFalse(self.cp.undo(2)[0])
        self.assertEqual(sibling.read_bytes(), b"mine")
        self.assertEqual(self.cp.checkpoint_count, 2)
        sibling.unlink()
        self.assertTrue(self.cp.undo(2)[0])
        self.assertFalse((self.root / "pkg").exists())

    async def test_delete_parent_after_writing_child(self):
        pkg = self.root / "pkg"
        pkg.mkdir()
        (pkg / "old.txt").write_bytes(b"before")
        await self.ok("write_file", file_path="pkg/new.txt", content="new")
        await self.ok("delete_file", file_path="pkg")
        self.assertTrue(self.cp.undo()[0])
        self.assertEqual((pkg / "old.txt").read_bytes(), b"before")
        self.assertFalse((pkg / "new.txt").exists())

    async def test_unreadable_directory_state_blocks_unforced_undo(self):
        with patch.object(Path, "iterdir", side_effect=PermissionError("busy")):
            await self.ok("create_directory", directory_path="pkg")
        self.assertFalse(self.cp.undo()[0])
        self.assertEqual(self.cp.checkpoint_count, 1)
        self.assertTrue((self.root / "pkg").is_dir())

    async def test_chained_move_delete_then_recreate_recovers_original(self):
        original = b"s" * (MAX_SNAPSHOT_FILE_BYTES + 1)
        (self.root / "a.bin").write_bytes(original)
        await self.ok("move_file", source="a.bin", destination="b.bin")
        await self.ok("move_file", source="b.bin", destination="c.bin")
        await self.ok("delete_file", file_path="c.bin")
        await self.ok("write_file", file_path="c.bin", content="replacement")
        self.assertTrue(self.cp.undo()[0])
        self.assertEqual((self.root / "a.bin").read_bytes(), original)
        self.assertFalse((self.root / "b.bin").exists())
        self.assertFalse((self.root / "c.bin").exists())

    async def test_reused_move_destination_keeps_sources_distinct(self):
        for name in ("first", "second"):
            (self.root / name).write_bytes(name.encode() + LARGE_TEXT)
            await self.ok("move_file", source=name, destination="shared")
            await self.ok("delete_file", file_path="shared")
        self.assertTrue(self.cp.undo()[0])
        for name in ("first", "second"):
            self.assertEqual((self.root / name).read_bytes(), name.encode() + LARGE_TEXT)

    async def test_large_overwrite_restore_retries_after_io_failure(self):
        original = b"header\n" + LARGE_TEXT
        target = self.root / "large.txt"
        target.write_bytes(original)
        await self.ok("read_file", file_path="large.txt", limit=1)
        await self.ok("write_file", file_path="large.txt", content="after")
        with patch("hydra_code.tools.checkpoints.shutil.copy2", side_effect=OSError("busy")):
            self.assertFalse(self.cp.undo()[0])
        self.assertEqual(target.read_bytes(), b"after")
        self.assertTrue(self.cp.undo()[0])
        self.assertEqual(target.read_bytes(), original)

    async def test_failed_large_edit_does_not_change_next_undo_version(self):
        target = self.root / "large.txt"
        before = LARGE_TEXT
        target.write_bytes(before)
        await self.ok("read_file", file_path="large.txt", limit=1)
        result = await self.call(
            "edit_file", file_path="large.txt", old_content="missing", new_content="new"
        )
        self.assertFalse(result.success)
        replacement = b"efg\n" + before
        target.write_bytes(replacement)
        await self.ok("read_file", file_path="large.txt", limit=1)
        await self.ok("write_file", file_path="large.txt", content="new")
        self.assertTrue(self.cp.undo()[0])
        self.assertEqual(target.read_bytes(), replacement)

    async def test_failed_backup_blocks_overwrite(self):
        target = self.root / "large.txt"
        original = LARGE_TEXT
        target.write_bytes(original)
        await self.ok("read_file", file_path="large.txt", limit=1)
        with patch("hydra_code.tools.checkpoints.shutil.copy2", side_effect=OSError("full")):
            result = await self.call("write_file", file_path="large.txt", content="new")
        self.assertFalse(result.success)
        self.assertEqual(self.cp.checkpoint_count, 0)
        self.assertEqual(target.read_bytes(), original)

    async def test_undo_large_move_then_recreate_source_recovers_original(self):
        original = b"orig" + LARGE_TEXT
        (self.root / "a.bin").write_bytes(original)
        await self.ok("move_file", source="a.bin", destination="b.bin")
        await self.ok("write_file", file_path="a.bin", content="replacement")
        self.assertTrue(self.cp.undo()[0])
        self.assertEqual((self.root / "a.bin").read_bytes(), original)
        self.assertFalse((self.root / "b.bin").exists())

    async def test_undo_large_dir_move_then_recreate_child_preserves_original(self):
        big_dir = self.root / "big_dir"
        big_dir.mkdir()
        for n in range(MAX_DIR_SNAPSHOT_FILES + 1):
            (big_dir / str(n)).write_bytes(f"orig{n}".encode())
        await self.ok("move_file", source="big_dir", destination="moved_dir")
        await self.ok("create_directory", directory_path="big_dir")
        await self.ok("write_file", file_path="big_dir/0", content="new0")
        await self.ok("write_file", file_path="big_dir/extra.txt", content="extra")
        self.assertTrue(self.cp.undo()[0])
        self.assertEqual((big_dir / "0").read_bytes(), b"orig0")
        self.assertFalse((big_dir / "extra.txt").exists())
        self.assertFalse((self.root / "moved_dir").exists())
        for n in range(MAX_DIR_SNAPSHOT_FILES + 1):
            self.assertTrue((big_dir / str(n)).exists())
