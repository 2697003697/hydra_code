"""第一批工程改进回归测试：/new 原地重置、--no-color/NO_COLOR、todo_write、GBK 编码探测、重试退避与只读工具并发。"""

import asyncio
import os
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai

from hydra_code import cli, input_handler
from hydra_code.ui import configure_console, console
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.config import Config, parse_config, save_config
from hydra_code.tools import (
    READ_ONLY_TOOLS,
    EditFileTool,
    ListDirectoryTool,
    ReadFileTool,
    SearchCodebaseTool,
    TodoWriteTool,
    ToolRegistry,
    ToolResult,
    WriteFileTool,
    get_default_tools,
)


def _api_response(status_code: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(
        status_code,
        headers=headers or {},
        request=httpx.Request("POST", "https://test.invalid/v1/chat/completions"),
    )


class NewResetAndNoColorTests(IsolatedAsyncioTestCase):
    async def test_slash_new_resets_in_place_reloads_config_and_keeps_overrides(self):
        with (
            TemporaryDirectory() as root,
            patch.object(Path, "home", return_value=Path(root)),
            patch.object(os, "environ", os.environ | {"HYDRA_TEST_KEY": "test-key"}),
        ):
            workdir = Path(root) / "proj"
            workdir.mkdir()
            cfg = parse_config({
                "working_directory": str(workdir),
                "auto_approve": False,
                "single_model_mode": True,
                "roles": {"fast": "m1"},
                "models": {
                    "m1": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "model-1"},
                    "m2": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "model-2"},
                },
            })
            save_config(cfg)

            seen_sessions: list[ChatSession] = []
            orig_create = cli._create_session

            def track_create(*args, **kwargs):
                sess = orig_create(*args, **kwargs)
                seen_sessions.append(sess)
                return sess

            async def fake_process(self, prompt):
                # 在执行 /new 前更新配置文件，验证原地重置会重新加载配置
                updated = parse_config({
                    "working_directory": str(workdir),
                    "auto_approve": False,
                    "single_model_mode": True,
                    "roles": {"fast": "m2"},
                    "models": {
                        "m1": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "model-1"},
                        "m2": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "model-2"},
                    },
                })
                save_config(updated)

            with (
                patch("hydra_code.orchestration.coordinator.create_client"),
                patch("subprocess.Popen", side_effect=AssertionError("should not spawn new process")),
                patch.object(cli, "_create_session", side_effect=track_create),
                patch.object(cli.ChatSession, "process_message", fake_process),
                patch.object(cli.Prompt, "ask", side_effect=["hi", "/new", "/exit"]),
                redirect_stdout(StringIO()),
            ):
                await cli.run_interactive(
                    cfg, auto_approve=True, working_dir=workdir, max_turns=7, no_color=True
                )

            self.assertEqual(len(seen_sessions), 2)
            first, second = seen_sessions
            self.assertNotEqual(first.session_id, second.session_id)
            self.assertEqual(second.working_dir, str(workdir))
            self.assertTrue(second.auto_approve)
            self.assertEqual(second.max_turns, 7)
            self.assertEqual(second.config.role_configs["fast"].use_model, "m2")

    def test_no_color_flag_and_env_disable_rich_and_prompt_colors(self):
        prev_no_color = console.no_color
        prev_color_system = console._color_system
        try:
            with patch.object(os, "environ", os.environ | {"NO_COLOR": "1"}):
                plain = input_handler.build_prompt_message("fast", True, True)
                self.assertIsInstance(plain, str)
                self.assertEqual(plain, "[fast | 规划 | 自动确认] > ")
                configure_console(no_color=False)
                self.assertTrue(console.no_color)
                self.assertIsNone(console.color_system)

            with patch.object(os, "environ", os.environ.copy()):
                os.environ.pop("NO_COLOR", None)
                plain_flag = input_handler.build_prompt_message("pro", no_color=True)
                self.assertIsInstance(plain_flag, str)
                self.assertEqual(plain_flag, "[pro] > ")
                configure_console(no_color=True)
                self.assertTrue(console.no_color)
                self.assertIsNone(console.color_system)
        finally:
            console.no_color = prev_no_color
            console._color_system = prev_color_system

        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            out = StringIO()
            with (
                patch("sys.argv", ["hydra", "--no-color", "--config"]),
                redirect_stdout(out),
            ):
                cli.main()
            self.assertNotIn("\x1b[", out.getvalue())
            # 恢复测试进程全局 console 状态
            console.no_color = prev_no_color
            console._color_system = prev_color_system


class TodoWriteToolTests(IsolatedAsyncioTestCase):
    async def test_todo_write_registered_validated_and_reset_with_session(self):
        self.assertIn("todo_write", READ_ONLY_TOOLS)
        tool_names = [t.name for t in get_default_tools()]
        self.assertIn("todo_write", tool_names)

        with TemporaryDirectory() as root:
            session = ChatSession(Config(auto_approve=False), root, interactive=False)
            registry = session.coordinator.tool_registry

            bad_res = await registry.execute(
                ToolCall("t0", "todo_write", {"items": [{"content": "x", "status": "bogus"}]}),
                root, role="fast",
            )
            self.assertFalse(bad_res.success)

            buf = StringIO()
            with redirect_stdout(buf):
                ok_res = await registry.execute(
                    ToolCall("t1", "todo_write", {
                        "title": "重构进度",
                        "items": [
                            {"id": "a", "content": "读取代码", "status": "completed"},
                            {"id": "b", "content": "编写测试", "status": "in_progress"},
                        ],
                    }),
                    root, role="fast",
                )
            self.assertTrue(ok_res.success)
            self.assertIn("1/2 已完成", ok_res.output)
            todo_tool = registry.get("todo_write")
            self.assertIsInstance(todo_tool, TodoWriteTool)
            self.assertEqual(len(todo_tool.todo_list.items), 2)

            session.coordinator.reset_context(session.work_history)
            self.assertEqual(todo_tool.todo_list.items, [])


class EncodingDetectionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    async def test_read_edit_and_search_preserve_gbk_and_utf8_bom(self):
        gbk_file = self.root / "legacy_gbk.py"
        original_gbk = "# 中文注释：订单处理\nMSG = '你好世界'\n"
        gbk_file.write_bytes(original_gbk.encode("gbk"))

        res_read = await ReadFileTool().execute({"file_path": str(gbk_file)}, str(self.root))
        self.assertTrue(res_read.success)
        self.assertIn("订单处理", res_read.output)
        self.assertIn("你好世界", res_read.output)
        self.assertIn("编码: gb18030", res_read.output)

        res_search = await SearchCodebaseTool().execute(
            {"pattern": "订单处理", "path": str(self.root)}, str(self.root)
        )
        self.assertTrue(res_search.success)
        self.assertIn("legacy_gbk.py", res_search.output)

        res_edit = await EditFileTool().execute(
            {"file_path": str(gbk_file), "old_content": "你好世界", "new_content": "欢迎光临"},
            str(self.root),
        )
        self.assertTrue(res_edit.success)
        raw_after = gbk_file.read_bytes()
        self.assertEqual(raw_after, "# 中文注释：订单处理\nMSG = '欢迎光临'\n".encode("gbk"))
        with self.assertRaises(UnicodeDecodeError):
            raw_after.decode("utf-8")

        bom_file = self.root / "bom.txt"
        bom_file.write_bytes("\ufeff第一行内容\n".encode("utf-8"))
        res_bom = await ReadFileTool().execute({"file_path": str(bom_file)}, str(self.root))
        self.assertTrue(res_bom.success)
        self.assertIn("第一行内容", res_bom.output)
        self.assertNotIn("\ufeff", res_bom.output)
        res_bom_edit = await EditFileTool().execute(
            {"file_path": str(bom_file), "old_content": "第一行", "new_content": "首行"},
            str(self.root),
        )
        self.assertTrue(res_bom_edit.success)
        self.assertTrue(bom_file.read_bytes().startswith(b"\xef\xbb\xbf"))


class RetryAndTimeoutTests(IsolatedAsyncioTestCase):
    async def test_retry_after_jitter_and_max_elapsed(self):
        client = OpenAICompatibleClient("key", "https://test.invalid", "model", request_timeout=45)
        self.assertEqual(client.request_timeout, 45.0)
        self.assertEqual(client._http_client.timeout.read, 45.0)
        self.assertEqual(client._http_client.timeout.connect, 30.0)

        # Retry-After 秒数优先于退避序列
        err_sec = openai.RateLimitError("429", response=_api_response(429, {"Retry-After": "1.5"}), body=None)
        self.assertEqual(client._parse_retry_after(err_sec), 1.5)
        future_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=5), usegmt=True)
        err_date = openai.RateLimitError("429", response=_api_response(429, {"Retry-After": future_date}), body=None)
        parsed_date = client._parse_retry_after(err_date)
        self.assertIsNotNone(parsed_date)
        self.assertTrue(1.0 <= parsed_date <= 7.0)

        sleeps: list[float] = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        client._client = MagicMock()
        client._client.chat.completions.create = AsyncMock(side_effect=[err_sec, "ok"])
        with patch("hydra_code.clients.openai_compatible.asyncio.sleep", side_effect=fake_sleep):
            res = await client._create_with_retry({"model": "m", "messages": []})
        self.assertEqual(res, "ok")
        self.assertEqual(sleeps, [1.5])

        # 无 Retry-After 时使用带 jitter 的指数退避
        sleeps.clear()
        err_plain = openai.RateLimitError("429", response=_api_response(429), body=None)
        client._client.chat.completions.create = AsyncMock(side_effect=[err_plain, err_plain, "ok"])
        with (
            patch("hydra_code.clients.openai_compatible.random.uniform", return_value=1.2),
            patch("hydra_code.clients.openai_compatible.asyncio.sleep", side_effect=fake_sleep),
        ):
            res2 = await client._create_with_retry({"model": "m", "messages": []})
        self.assertEqual(res2, "ok")
        self.assertEqual(sleeps, [1.2, 2.4])

        # Retry-After 超出 max_retry_elapsed 时立即放弃重试
        client.max_retry_elapsed = 2.0
        err_long = openai.RateLimitError("429", response=_api_response(429, {"Retry-After": "10"}), body=None)
        client._client.chat.completions.create = AsyncMock(side_effect=[err_long])
        with self.assertRaises(Exception):
            await client._create_with_retry({"model": "m", "messages": []})
        self.assertEqual(client._client.chat.completions.create.await_count, 1)

    def test_config_timeout_precedence_roundtrip(self):
        cfg = parse_config({
            "request_timeout": 90,
            "models": {
                "m1": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "m1", "request_timeout": 180},
                "m2": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "m2"},
            },
            "roles": {
                "fast": "m1",
                "pro": "m2",
                "sonnet": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "s", "request_timeout": 30},
            },
        })
        self.assertEqual(cfg.get_role_timeout("fast"), 180.0)
        self.assertEqual(cfg.get_role_timeout("pro"), 90.0)
        self.assertEqual(cfg.get_role_timeout("sonnet"), 30.0)
        self.assertEqual(cfg.get_role_timeout("opus"), 90.0)
        self.assertEqual(Config().get_role_timeout("fast"), 120.0)


class ConcurrentReadOnlyBatchTests(IsolatedAsyncioTestCase):
    async def test_contiguous_readonly_calls_run_concurrently_with_barrier_and_order(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            (base / "a.txt").write_text("alpha", encoding="utf-8")
            (base / "b.txt").write_text("beta", encoding="utf-8")
            (base / ".env").write_text("SECRET=1", encoding="utf-8")

            registry = ToolRegistry(auto_approve=False, interactive=False)
            both_entered = asyncio.Event()
            entered = 0
            order_log: list[str] = []

            class BarrierReadTool(ReadFileTool):
                async def execute(self, arguments, working_dir):
                    nonlocal entered
                    fp = str(arguments.get("file_path", ""))
                    order_log.append(f"start:{Path(fp).name}")
                    entered += 1
                    if entered == 2:
                        both_entered.set()
                    await asyncio.wait_for(both_entered.wait(), timeout=2.0)
                    order_log.append(f"end:{Path(fp).name}")
                    return ToolResult(True, f"read:{Path(fp).name}")

            class OrderedWriteTool(WriteFileTool):
                async def execute(self, arguments, working_dir):
                    order_log.append("write")
                    return ToolResult(True, "wrote")

            registry.register(BarrierReadTool())
            registry.register(ListDirectoryTool())
            registry.register(OrderedWriteTool())

            calls = [
                ToolCall("r1", "read_file", {"file_path": str(base / "a.txt")}),
                ToolCall("r2", "read_file", {"file_path": str(base / "b.txt")}),
                ToolCall("w1", "write_file", {"file_path": str(base / "out.txt"), "content": "x"}),
                ToolCall("env", "read_file", {"file_path": str(base / ".env")}),
            ]
            results = await registry.execute_batch(calls, str(base), role="fast")

            self.assertEqual(len(results), 4)
            self.assertEqual(results[0].output, "read:a.txt")
            self.assertEqual(results[1].output, "read:b.txt")
            # 非交互模式下 write_file 与敏感 .env 读取均作为屏障被拒绝，且晚于并发只读批次
            self.assertFalse(results[2].success)
            self.assertFalse(results[3].success)
            self.assertNotIn("write", order_log)
            self.assertTrue(all(x.endswith(("a.txt", "b.txt")) for x in order_log))
            self.assertTrue(both_entered.is_set())
