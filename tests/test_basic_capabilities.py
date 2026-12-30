"""Offline regression tests covering tier-1 hardening and tier-2 UX capabilities."""

import json
import os
import socket
from contextlib import asynccontextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import httpx

from hydra_code import cli, session_store
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.codebase import SmartContext, load_project_instructions
from hydra_code.config import Config, parse_config
from hydra_code.input_handler import HydraCompleter
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import (
    CheckpointManager,
    DeleteFileTool,
    EditFileTool,
    FetchUrlTool,
    MoveFileTool,
    ReadFileTool,
    RunCommandTool,
    SearchCodebaseTool,
    SearchFilesTool,
    WriteFileTool,
)
from hydra_code.tools.command_tools import _decode_output, _truncate_head_tail


class _FakeStreamResponse:
    def __init__(self, status_code=200, headers=None, chunks=(), url="https://example.com/page", encoding="utf-8"):
        self.status_code = status_code
        self.headers = headers or {"content-type": "text/plain; charset=utf-8"}
        self._chunks = list(chunks)
        self.url = httpx.URL(url)
        self.encoding = encoding
        self.reason_phrase = "OK" if status_code < 400 else "Redirect"

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("GET", str(self.url))
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError("err", request=req, response=resp)

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk


class _FakeAsyncClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    @asynccontextmanager
    async def stream(self, method, url, follow_redirects=False, headers=None, extensions=None):
        self.calls.append((method, url, follow_redirects, headers, extensions))
        yield self._responses.pop(0)


class FetchUrlSecurityTests(IsolatedAsyncioTestCase):
    async def test_dns_resolving_to_loopback_is_blocked(self):
        loopback_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        fake_client = _FakeAsyncClient([])
        with (
            patch("hydra_code.tools.network_tools.socket.getaddrinfo", return_value=loopback_info),
            patch("hydra_code.tools.network_tools.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await FetchUrlTool().execute({"url": "https://evil.example"}, ".")
        self.assertFalse(result.success)
        self.assertIn("blocked", result.error.lower())
        self.assertEqual(fake_client.calls, [])

    async def test_redirect_to_internal_address_is_blocked(self):
        public_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        redir = _FakeStreamResponse(
            status_code=302,
            headers={"location": "http://127.0.0.1/secret"},
            url="https://public.example/start",
        )
        fake_client = _FakeAsyncClient([redir])
        with (
            patch("hydra_code.tools.network_tools.socket.getaddrinfo", return_value=public_info),
            patch("hydra_code.tools.network_tools.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await FetchUrlTool().execute({"url": "https://public.example/start"}, ".")
        self.assertFalse(result.success)
        self.assertIn("blocked", result.error.lower())
        self.assertEqual(len(fake_client.calls), 1)
        self.assertFalse(fake_client.calls[0][2])

    async def test_response_body_bytes_cap_truncates_stream(self):
        public_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        big_chunk = b"a" * (1024 * 1024)
        resp = _FakeStreamResponse(
            status_code=200,
            headers={"content-type": "text/plain"},
            chunks=[big_chunk, big_chunk, big_chunk],
            url="https://public.example/huge.txt",
        )
        fake_client = _FakeAsyncClient([resp])
        with (
            patch("hydra_code.tools.network_tools.socket.getaddrinfo", return_value=public_info),
            patch("hydra_code.tools.network_tools.httpx.AsyncClient", return_value=fake_client),
        ):
            result = await FetchUrlTool().execute({"url": "https://public.example/huge.txt", "max_length": 500}, ".")
        self.assertTrue(result.success)
        self.assertIn("超过 2MB 上限", result.output)


class RunCommandTests(IsolatedAsyncioTestCase):
    def test_schema_exposes_timeout_and_gbk_decode_and_head_tail_truncation(self):
        defn = RunCommandTool().get_definition()
        self.assertIn("timeout", defn.parameters["properties"])

        gbk_bytes = "找不到文件".encode("gbk")
        with patch("hydra_code.tools.command_tools.locale.getpreferredencoding", return_value="cp936"):
            self.assertEqual(_decode_output(gbk_bytes), "找不到文件")

        long_out = "HEAD-START\n" + ("m" * 10000) + "\nTAIL-TRACEBACK-END"
        truncated = _truncate_head_tail(long_out)
        self.assertLessEqual(len(truncated), 8000)
        self.assertIn("HEAD-START", truncated)
        self.assertIn("TAIL-TRACEBACK-END", truncated)
        self.assertIn("已省略中间", truncated)

    async def test_timeout_invokes_kill_process_tree(self):
        fake_proc = MagicMock()
        fake_proc.pid = 12345
        fake_proc.returncode = None
        fake_proc.communicate = AsyncMock(side_effect=TimeoutError())
        with (
            patch("hydra_code.tools.command_tools.asyncio.create_subprocess_shell", AsyncMock(return_value=fake_proc)),
            patch("hydra_code.tools.command_tools._kill_process_tree", AsyncMock()) as killer,
        ):
            code, output = await RunCommandTool()._run_single_command("sleep 10", ".", 1)
        self.assertEqual(code, -1)
        self.assertIn("timed out", output)
        killer.assert_awaited_once_with(fake_proc)


class SearchAndFileBoundaryTests(IsolatedAsyncioTestCase):
    async def test_search_files_ignores_venv_git_and_gitignore(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            (base / ".gitignore").write_text("ignored_dir/\n*.log\n", encoding="utf-8")
            (base / "app.py").write_text("print(1)\n", encoding="utf-8")
            (base / "sub").mkdir()
            (base / "sub" / "mod.py").write_text("print(2)\n", encoding="utf-8")
            (base / ".venv" / "lib").mkdir(parents=True)
            (base / ".venv" / "lib" / "pkg.py").write_text("x=1\n", encoding="utf-8")
            (base / "ignored_dir").mkdir()
            (base / "ignored_dir" / "skip.py").write_text("x=1\n", encoding="utf-8")

            res = await SearchFilesTool().execute({"pattern": "**/*.py"}, root)
            self.assertTrue(res.success)
            self.assertIn("app.py", res.output)
            self.assertIn("mod.py", res.output)
            self.assertNotIn("pkg.py", res.output)
            self.assertNotIn("skip.py", res.output)

    async def test_search_code_single_file_dockerfile_filter_limits_and_truncation_notice(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            single = base / "only.py"
            single.write_text("TARGET_SINGLE = 1\n", encoding="utf-8")
            (base / "Dockerfile").write_text("FROM python:3.13\nRUN echo DOCKER_HIT\n", encoding="utf-8")
            (base / "bin.dat").write_bytes(b"\x00\x01DOCKER_HIT\x00")
            (base / "huge.txt").write_text("DOCKER_HIT\n" * 120000, encoding="utf-8")
            many = base / "many.py"
            many.write_text("MANY_HIT = 1\n" * 65, encoding="utf-8")

            r_single = await SearchCodebaseTool().execute({"pattern": "TARGET_SINGLE", "path": "only.py"}, root)
            self.assertTrue(r_single.success)
            self.assertIn("TARGET_SINGLE", r_single.output)

            r_docker = await SearchCodebaseTool().execute({"pattern": "DOCKER_HIT"}, root)
            self.assertTrue(r_docker.success)
            self.assertIn("Dockerfile", r_docker.output)
            self.assertNotIn("bin.dat", r_docker.output)
            self.assertNotIn("huge.txt", r_docker.output)

            r_filtered = await SearchCodebaseTool().execute(
                {"pattern": "MANY_HIT", "file_pattern": "*.js"}, root
            )
            self.assertEqual(r_filtered.output, "No matches found.")

            r_many = await SearchCodebaseTool().execute({"pattern": "MANY_HIT"}, root)
            self.assertTrue(r_many.success)
            self.assertIn("共找到 65 处匹配", r_many.output)
            self.assertIn("仅显示前 50 处", r_many.output)

    async def test_read_file_binary_detection_long_line_and_move_creates_parent(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            bin_path = base / "img.png"
            bin_path.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            r_bin = await ReadFileTool().execute({"file_path": "img.png"}, root)
            self.assertFalse(r_bin.success)
            self.assertIn("Binary file", r_bin.error)

            long_path = base / "min.js"
            long_path.write_text("a" * 5000 + "\nsecond\n", encoding="utf-8")
            r_long = await ReadFileTool().execute({"file_path": "min.js"}, root)
            self.assertTrue(r_long.success)
            self.assertIn("已截断", r_long.output)

            src = base / "src.txt"
            src.write_text("hello", encoding="utf-8")
            dst = base / "nested" / "deep" / "dst.txt"
            r_move = await MoveFileTool().execute({"source": "src.txt", "destination": str(dst)}, root)
            self.assertTrue(r_move.success)
            self.assertEqual(dst.read_text(encoding="utf-8"), "hello")
            self.assertFalse(src.exists())


class ClientAndMemoryTests(IsolatedAsyncioTestCase):
    async def test_chat_stream_enable_thinking_and_fallback_and_aclose(self):
        async def fake_stream():
            delta = SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

        client = OpenAICompatibleClient("key", "https://dashscope.example/v1", "qwen-plus", provider="openai")
        client.retry_delays = (0.0, 0.0)
        client._client = MagicMock()
        client._client.close = AsyncMock()
        client._http_client = MagicMock()
        client._http_client.is_closed = False
        client._http_client.aclose = AsyncMock()

        create = AsyncMock(side_effect=[
            Exception("400 unknown parameter: enable_thinking"),
            fake_stream(),
        ])
        client._client.chat.completions.create = create

        msg = await client.chat_stream([Message(Role.USER, "hi")])
        self.assertEqual(msg.content, "ok")
        self.assertEqual(create.await_args_list[0].kwargs["extra_body"], {"enable_thinking": True})
        self.assertNotIn("extra_body", create.await_args_list[1].kwargs)
        self.assertFalse(client._supports_enable_thinking)

        await client.aclose()
        client._client.close.assert_awaited_once()
        client._http_client.aclose.assert_awaited_once()

    async def test_single_model_compaction_injects_memory_summary_when_turns_dropped(self):
        with (
            TemporaryDirectory() as root,
            patch("hydra_code.memory._get_encoder") as enc,
            redirect_stdout(StringIO()),
        ):
            enc.return_value.encode.side_effect = list
            cfg = Config(auto_approve=True)
            cfg.role_configs["fast"].context_window = 32_768
            session = ChatSession(cfg, root)
            session.memory.summaries.append("用户此前完成了登录模块设计")
            session.messages.append(Message(Role.USER, "huge " + "h" * 30000))
            session.messages.append(Message(Role.ASSISTANT, "old reply"))
            session.messages.append(Message(Role.USER, "current"))
            compact = session._get_compact_messages()
            self.assertIn("已压缩的历史记忆", compact[0].content)
            self.assertIn("登录模块设计", compact[0].content)


class ProjectInstructionsAndSmartContextTests(TestCase):
    def test_instruction_priority_smart_context_cleanup_and_hydra_ui(self):
        import hydra_code

        self.assertTrue(hasattr(hydra_code, "HydraUI"))
        self.assertFalse(hasattr(hydra_code, "ClaudeStyleUI"))

        with TemporaryDirectory() as root:
            base = Path(root)
            (base / "CLAUDE.md").write_text("from claude", encoding="utf-8")
            (base / "AGENTS.md").write_text("from agents", encoding="utf-8")
            (base / "HYDRA.md").write_text("from hydra", encoding="utf-8")
            block, loaded = load_project_instructions(base)
            self.assertEqual(loaded, ["HYDRA.md"])
            self.assertIn("from hydra", block)

            (base / ".gitignore").write_text("secret/\n", encoding="utf-8")
            (base / "secret").mkdir()
            (base / "secret" / "hidden.py").write_text("x=1\n", encoding="utf-8")
            (base / "main.py").write_text("print('hi')\n", encoding="utf-8")

            ctx = SmartContext(base)
            self.assertFalse(hasattr(ctx, "_count_lines"))
            self.assertFalse(hasattr(ctx, "get_full_context"))
            ctx.scan()
            paths = [f.path for f in ctx.files]
            self.assertIn("main.py", paths)
            self.assertNotIn("secret/hidden.py", paths)
            self.assertNotIn("0行", ctx.get_lightweight_context())


class AutoSimpleFallbackTests(IsolatedAsyncioTestCase):
    async def test_quick_response_prefers_pro_before_sonnet_and_opus(self):
        with TemporaryDirectory() as root, redirect_stdout(StringIO()):
            session = ChatSession(Config(auto_approve=True), root)
            pro_client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
            pro_client.chat_stream.side_effect = [
                Message(role=Role.ASSISTANT, content='{"complexity":"simple","strategy":"single"}'),
                Message(role=Role.ASSISTANT, content="pro handled"),
            ]
            opus_client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
            session.coordinator.agents = {
                ModelRole.PRO: ModelAgent(ModelRole.PRO, "pro-m", pro_client),
                ModelRole.OPUS: ModelAgent(ModelRole.OPUS, "opus-m", opus_client),
            }
            session.set_mode("auto")
            await session.process_message("简单问题")
            self.assertEqual(pro_client.chat_stream.await_count, 2)
            self.assertEqual(opus_client.chat_stream.await_count, 0)
            simple_call = pro_client.chat_stream.await_args_list[1].kwargs
            simple_sys = simple_call["messages"][0].content
            simple_tools = {t.name for t in simple_call["tools"]}
            self.assertIn("核心工程纪律", simple_sys)
            self.assertIn("get_file_info", simple_sys)
            self.assertIn("delete_file", simple_tools)
            self.assertIn("get_file_info", simple_tools)


class CheckpointUndoAndDiffTests(IsolatedAsyncioTestCase):
    async def test_checkpoint_diff_and_undo_restores_create_edit_and_delete(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            keep = base / "keep.txt"
            keep.write_text("line1\nline2\n", encoding="utf-8")
            victim = base / "victim.txt"
            victim.write_text("bye\n", encoding="utf-8")

            mgr = CheckpointManager()
            mgr.begin_turn("batch edit")

            c1 = mgr.capture_before("write_file", {"file_path": "created.txt"}, root)
            await WriteFileTool().execute({"file_path": "created.txt", "content": "fresh"}, root)
            mgr.mark_mutated(c1)

            c2 = mgr.capture_before("edit_file", {"file_path": "keep.txt"}, root)
            await EditFileTool().execute(
                {"file_path": "keep.txt", "old_content": "line2", "new_content": "LINE2"}, root
            )
            mgr.mark_mutated(c2)

            c3 = mgr.capture_before("delete_file", {"file_path": "victim.txt"}, root)
            await DeleteFileTool().execute({"file_path": "victim.txt"}, root)
            mgr.mark_mutated(c3)

            diffs = {rel: (status, lines) for rel, status, lines in mgr.get_latest_diff(root)}
            self.assertEqual(diffs["created.txt"][0], "created")
            self.assertEqual(diffs["keep.txt"][0], "modified")
            self.assertEqual(diffs["victim.txt"][0], "deleted")

            ok, _ = mgr.undo(1)
            self.assertTrue(ok)
            self.assertFalse((base / "created.txt").exists())
            self.assertEqual(keep.read_text(encoding="utf-8"), "line1\nline2\n")
            self.assertEqual(victim.read_text(encoding="utf-8"), "bye\n")


class SessionPersistenceAndPipeTests(IsolatedAsyncioTestCase):
    def test_session_save_list_resume_round_trip(self):
        with (
            TemporaryDirectory() as root,
            patch.object(Path, "home", return_value=Path(root)),
            patch("hydra_code.memory._get_encoder") as enc,
            redirect_stdout(StringIO()),
        ):
            enc.return_value.encode.side_effect = list
            s1 = ChatSession(Config(auto_approve=True), root)
            s1.set_mode("leader", leader_role="sonnet")
            s1.messages.append(Message(Role.USER, "你好，帮我规划"))
            s1.messages.append(Message(Role.ASSISTANT, "好的，这是方案"))
            s1.work_history.add_file_created("plan.md")
            saved_path = s1.save_to_store()
            self.assertIsNotNone(saved_path)

            items = session_store.list_sessions(working_dir=root)
            self.assertEqual(len(items), 1)
            self.assertIn("你好，帮我规划", items[0]["preview"])

            s2 = ChatSession(Config(auto_approve=True), root)
            ok, msg = s2.load_from_store("1")
            self.assertTrue(ok)
            self.assertIn(s1.session_id, msg)
            self.assertEqual(s2.mode, "leader")
            self.assertEqual(s2.leader_role, ModelRole.SONNET)
            self.assertEqual(s2.work_history.files_created, ["plan.md"])
            self.assertTrue(any(m.content == "好的，这是方案" for m in s2.messages))

    def test_completer_suggests_commands_and_at_files(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            (base / "alpha.py").write_text("x=1\n", encoding="utf-8")
            (base / ".venv").mkdir()
            (base / ".venv" / "alpha_skip.py").write_text("x=1\n", encoding="utf-8")
            cfg = parse_config({
                "models": {"m1": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "m1"}},
            })
            completer = HydraCompleter(base, cfg)
            cmd_items = [x[0] for x in completer.iter_suggestions("/un")]
            self.assertIn("/undo", cmd_items)
            model_items = [x[0] for x in completer.iter_suggestions("/model use fast ")]
            self.assertEqual(model_items, ["m1"])
            file_items = [x[0] for x in completer.iter_suggestions("请看 @alp")]
            self.assertEqual(file_items, ["alpha.py"])

    def test_cli_pipe_input_and_nonzero_exit_on_error(self):
        captured = []

        async def fake_process(session, prompt):
            captured.append(prompt)
            session.last_error = "boom"

        with (
            TemporaryDirectory() as root,
            patch.object(Path, "home", return_value=Path(root)),
            # 仅替换测试读取的环境副本。Windows 下 patch.dict 清空再恢复会丢失空值环境变量。
            patch.object(os, "environ", os.environ | {"HYDRA_TEST_KEY": "test-key"}),
        ):
            cfg = parse_config({
                "working_directory": root,
                "single_model_mode": True,
                "roles": {"fast": "m1"},
                "models": {"m1": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "m1"}},
            })
            cli.save_config(cfg)
            with (
                patch("sys.argv", ["hydra", "审查改动"]),
                patch("sys.stdin", StringIO("diff --git a/x b/x")),
                patch("hydra_code.orchestration.coordinator.create_client"),
                patch.object(cli.ChatSession, "process_message", fake_process),
                redirect_stdout(StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    cli.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertEqual(len(captured), 1)
            self.assertIn("审查改动", captured[0])
            self.assertIn("diff --git a/x b/x", captured[0])


class UIStyleAndWorkerStatusTests(IsolatedAsyncioTestCase):
    def test_renderers_handle_markup_order_and_thinking_completion(self):
        from rich.console import Console
        from hydra_code.ui import LeaderMonitor, ParallelMonitor, StreamRenderer, ui

        buf = StringIO()
        c = Console(file=buf, width=100, force_terminal=False)

        # 思考内容含方括号不会触发 MarkupError；完成后标题切换
        sr = StreamRenderer()
        sr.update_thinking("检查类型 list[str] 和 [/red] [invalid]")
        c.print(sr)
        self.assertIn("list[str]", buf.getvalue())
        self.assertIn("思考中", buf.getvalue())

        buf.truncate(0)
        buf.seek(0)
        sr.update_content("最终正文")
        c.print(sr)
        self.assertIn("已完成", buf.getvalue())
        self.assertNotIn("思考中", buf.getvalue())

        # LeaderMonitor 按插入顺序显示（task_2 在 task_10 前），支持 detail 与方括号转义
        lm = LeaderMonitor()
        lm.add_task("task_2", "处理 [id] 路由 [/bold]", "fast", "running", detail="执行 read_file")
        lm.add_task("task_10", "后续任务", "pro", "pending")
        lm.add_log("日志含 [bold] 和 [/red]")
        buf.truncate(0)
        buf.seek(0)
        c.print(lm)
        out = buf.getvalue()
        self.assertLess(out.index("处理 [id]"), out.index("后续任务"))
        self.assertIn("执行 read_file", out)

        # ParallelMonitor 同样转义方括号
        pm = ParallelMonitor()
        pm.update_task("pages/[id].tsx", "生成中")
        pm.add_log("测试 [/cyan]")
        c.print(pm)

        # 其余统一组件正常渲染不抛错
        with redirect_stdout(StringIO()):
            ui.print_banner()
            ui.print_welcome("/tmp/demo", "leader:opus", ["fast", "opus"], ["HYDRA.md"])
            ui.print_turn_header("Leader 模式 · opus")
            ui.print_turn_footer(1.2, None, extra="阶段 done")
            ui.print_phase("并行协作", "描述 [/red]")
            ui.print_module_status([{"name": "a[0]", "role": "fast", "completed": True}])
            ui.print_error("出错 [/bold]")
            ui.print_stats({"状态": "ok"})
            ui.print_goodbye()

    def test_monitors_and_stream_strip_ambiguous_east_asian_width_chars(self):
        import unicodedata
        from rich.console import Console
        from hydra_code.ui import LeaderMonitor, ParallelMonitor, StreamRenderer

        box_chars = set("┌┐└┘├┤┬┴┼─│╭╮╰╯")
        ambiguous_sample = "测试“中文引号”和‘单引号’……◆·→—•●○▶⚠"

        lm = LeaderMonitor()
        lm.leader_role = "opus"
        lm.set_phase(ambiguous_sample)
        lm.add_task("t1", ambiguous_sample, "fast", "running", detail=ambiguous_sample)
        lm.add_log(ambiguous_sample)

        pm = ParallelMonitor()
        pm.title = f"并行 {ambiguous_sample}"
        pm.update_task(ambiguous_sample, ambiguous_sample)
        pm.add_log(ambiguous_sample)

        sr = StreamRenderer()
        sr.update_thinking(ambiguous_sample)

        for renderable in (lm, pm, sr):
            buf = StringIO()
            Console(file=buf, width=80, force_terminal=False).print(renderable)
            for line in buf.getvalue().splitlines():
                bad = [
                    ch for ch in line
                    if ch not in box_chars
                    and ord(ch) >= 128
                    and unicodedata.east_asian_width(ch) == "A"
                ]
                self.assertEqual(bad, [], f"渲染行包含歧义宽度字符 {bad}: {line!r}")

    def test_show_latest_diff_escapes_bracket_paths(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            rel = "pages/[id].tsx"
            target = base / rel
            target.parent.mkdir(parents=True)
            target.write_text("old\n", encoding="utf-8")

            session = ChatSession(Config(auto_approve=True), root)
            mgr = session.coordinator.tool_registry.checkpoints
            mgr.begin_turn("bracket path")
            captured = mgr.capture_before("edit_file", {"file_path": rel}, root)
            target.write_text("new\n", encoding="utf-8")
            mgr.mark_mutated(captured)

            buf = StringIO()
            with redirect_stdout(buf):
                cli.show_latest_diff(session)
            out = buf.getvalue()
            self.assertIn("pages", out)
            self.assertIn("[id].tsx", out)

    async def test_leader_and_parallel_workers_do_not_print_body_or_code(self):
        from hydra_code.orchestration.leader import LeaderCollaborator
        from hydra_code.orchestration.parallel import ParallelCollaborator
        from hydra_code.tools import ToolRegistry, get_default_tools

        with TemporaryDirectory() as root:
            registry = ToolRegistry(auto_approve=True)
            for tool in get_default_tools():
                registry.register(tool)

            secret_worker_text = "WORKER_SECRET_BODY_999"
            secret_file_code = "SECRET_CODE_LINE_888"

            # Leader 模式：Worker 输出与 write_file 内容均不得打印到 stdout，仅 Leader 总结可见
            opus_client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
            opus_client.chat_stream.side_effect = [
                Message(role=Role.ASSISTANT, tool_calls=[
                    ToolCall("d1", "delegate_task", {
                        "worker_role": "fast",
                        "task_description": "写文件",
                        "target_files": ["w.py"],
                    })
                ]),
                Message(role=Role.ASSISTANT, tool_calls=[
                    ToolCall("f1", "finish_task", {"summary": "LEADER_FINAL_OK"})
                ]),
            ]
            fast_client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
            fast_client.chat_stream.side_effect = [
                Message(role=Role.ASSISTANT, content=secret_worker_text, tool_calls=[
                    ToolCall("wf", "write_file", {"file_path": "w.py", "content": secret_file_code})
                ]),
                Message(role=Role.ASSISTANT, content=secret_worker_text),
            ]
            leader = LeaderCollaborator(
                {
                    ModelRole.OPUS: ModelAgent(ModelRole.OPUS, "opus-m", opus_client),
                    ModelRole.FAST: ModelAgent(ModelRole.FAST, "fast-m", fast_client),
                },
                registry, root,
            )
            out_leader = StringIO()
            with redirect_stdout(out_leader):
                summary = await leader.execute("task")
            self.assertEqual(summary, "LEADER_FINAL_OK")
            self.assertNotIn(secret_worker_text, out_leader.getvalue())
            self.assertNotIn(secret_file_code, out_leader.getvalue())

            # Parallel 模式：Worker 正文与 write_file 内容同样不得打印到 stdout
            plan = {"modules": [{"name": "m1", "role": "fast", "target_files": ["p.py"]}]}
            p_opus = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
            p_opus.chat_stream.side_effect = [
                Message(role=Role.ASSISTANT, content=json.dumps(plan)),
                Message(role=Role.ASSISTANT, content="PARALLEL_FINAL_OK"),
            ]
            p_fast = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
            p_fast.chat_stream.side_effect = [
                Message(role=Role.ASSISTANT, content=secret_worker_text, tool_calls=[
                    ToolCall("wp", "write_file", {"file_path": "p.py", "content": secret_file_code})
                ]),
                Message(role=Role.ASSISTANT, content=secret_worker_text),
            ]
            parallel = ParallelCollaborator(
                {
                    ModelRole.OPUS: ModelAgent(ModelRole.OPUS, "opus-m", p_opus),
                    ModelRole.FAST: ModelAgent(ModelRole.FAST, "fast-m", p_fast),
                },
                registry, root,
            )
            out_parallel = StringIO()
            with redirect_stdout(out_parallel):
                p_summary = await parallel.execute("build")
            self.assertEqual(p_summary, "PARALLEL_FINAL_OK")
            self.assertNotIn(secret_worker_text, out_parallel.getvalue())
            self.assertNotIn(secret_file_code, out_parallel.getvalue())

    def test_stream_renderer_waiting_state_and_mark_finished(self):
        from rich.console import Console
        from hydra_code.ui import StreamRenderer

        sr = StreamRenderer()
        buf = StringIO()
        Console(file=buf, width=100, force_terminal=False).print(sr)
        waiting_out = buf.getvalue()
        self.assertIn("等待模型响应", waiting_out)
        self.assertIn("s)", waiting_out)

        sr.mark_finished()
        buf = StringIO()
        Console(file=buf, width=100, force_terminal=False).print(sr)
        self.assertEqual(buf.getvalue().strip(), "")

    def test_stream_renderer_thinking_only_finishes_and_cli_monitor_cancels(self):
        import asyncio
        import unicodedata
        from rich.console import Console
        from hydra_code.ui import StreamRenderer, ui

        box_chars = set("┌┐└┘├┤┬┴┼─│╭╮╰╯")
        sr = StreamRenderer()
        sr.update_thinking("只输出了思考过程，随后中断。")
        buf = StringIO()
        Console(file=buf, width=100, force_terminal=False).print(sr)
        self.assertIn("思考中", buf.getvalue())

        sr.mark_finished()
        buf = StringIO()
        Console(file=buf, width=100, force_terminal=False).print(sr)
        finished_out = buf.getvalue()
        self.assertIn("已完成", finished_out)
        self.assertNotIn("思考中", finished_out)
        for line in finished_out.splitlines():
            bad = [
                ch for ch in line
                if ch not in box_chars
                and ord(ch) >= 128
                and unicodedata.east_asian_width(ch) == "A"
            ]
            self.assertEqual(bad, [], f"思考完成渲染包含歧义宽度字符 {bad}: {line!r}")

        lm = ui.create_leader_monitor("opus", 5)
        lm.add_task("t1", "执行中任务", "pro", "running", detail="思考中")
        lm.set_phase("第 1 轮：Leader 思考中...")
        with redirect_stdout(StringIO()):
            with self.assertRaises(asyncio.CancelledError):
                with ui.live_monitor(lm, refresh_per_second=4):
                    raise asyncio.CancelledError()
        self.assertEqual(lm.tasks["t1"]["status"], "failed")
        self.assertEqual(lm.tasks["t1"]["detail"], "已取消")
        self.assertEqual(lm.phase, "已取消")

        pm = ui.create_parallel_monitor("并行执行")
        pm.update_task("m1", "思考中")
        with redirect_stdout(StringIO()):
            with self.assertRaises(asyncio.CancelledError):
                with ui.live_monitor(pm, refresh_per_second=4):
                    raise asyncio.CancelledError()
        self.assertEqual(pm.tasks["m1"], "已取消")

    def test_stream_renderer_markdown_cache_tool_chars_and_no_ambiguous_chars(self):
        import unicodedata
        from rich.console import Console
        from hydra_code.ui import StreamRenderer

        box_chars = set("┌┐└┘├┤┬┴┼─│╭╮╰╯")

        # 思考流超过 6 行时滚动截断为最后 6 行，标题含字数与耗时
        sr = StreamRenderer()
        for i in range(10):
            sr.update_thinking(f"思考行{i}\n")
        buf = StringIO()
        Console(file=buf, width=100, force_terminal=False).print(sr)
        think_out = buf.getvalue()
        self.assertNotIn("思考行2", think_out)
        self.assertIn("思考行9", think_out)
        self.assertIn("字 |", think_out)

        # Markdown 对象在无新内容时复用，有新内容时刷新
        sr.update_content("第一段")
        sr.__rich__()
        first_md = sr._cached_markdown
        self.assertIsNotNone(first_md)
        sr.__rich__()
        self.assertIs(sr._cached_markdown, first_md)
        sr.update_content("第二段")
        sr.__rich__()
        self.assertIsNot(sr._cached_markdown, first_md)

        # 工具参数长度 O(1) 累加，且等待/进行中/已完成三种状态都不含 eaw=A 字符
        sr.update_tool("write_file“测试”", "")
        self.assertEqual(sr.tool_args_chars, 0)
        sr.update_tool("write_file“测试”", "abcd")
        sr.update_tool("write_file“测试”", "ef")
        self.assertEqual(sr.tool_args_chars, 6)

        for label, obj, finish in (
            ("waiting", StreamRenderer(), False),
            ("tool_active", sr, False),
            ("tool_finished", sr, True),
        ):
            if finish:
                obj.mark_finished()
            buf = StringIO()
            Console(file=buf, width=100, force_terminal=False).print(obj)
            out = buf.getvalue()
            if label == "tool_active":
                self.assertIn("已接收 6 字", out)
            elif label == "tool_finished":
                self.assertIn("参数 6 字", out)
            for line in out.splitlines():
                bad = [
                    ch for ch in line
                    if ch not in box_chars
                    and ord(ch) >= 128
                    and unicodedata.east_asian_width(ch) == "A"
                ]
                self.assertEqual(bad, [], f"{label} 渲染行包含歧义宽度字符 {bad}: {line!r}")

    async def test_chat_stream_notifies_tool_name_before_arguments(self):
        client = OpenAICompatibleClient(
            api_key="test-key",
            base_url="https://test.invalid/v1",
            model_name="test-model",
        )
        try:
            async def fake_stream():
                yield SimpleNamespace(
                    usage=None,
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                reasoning_content=None,
                                content=None,
                                tool_calls=[
                                    SimpleNamespace(
                                        index=0,
                                        id="call_1",
                                        function=SimpleNamespace(name="write_file", arguments=""),
                                    )
                                ],
                            )
                        )
                    ],
                )
                yield SimpleNamespace(
                    usage=None,
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                reasoning_content=None,
                                content=None,
                                tool_calls=[
                                    SimpleNamespace(
                                        index=0,
                                        id=None,
                                        function=SimpleNamespace(name=None, arguments='{"a":1}'),
                                    )
                                ],
                            )
                        )
                    ],
                )

            events: list[tuple[str, str]] = []
            with patch.object(client, "_create_with_retry", new=AsyncMock(return_value=fake_stream())):
                msg = await client.chat_stream(
                    messages=[Message(role=Role.USER, content="hi")],
                    on_tool_update=lambda name, chunk: events.append((name, chunk)),
                )
            self.assertEqual(events, [("write_file", ""), ("write_file", '{"a":1}')])
            self.assertEqual(len(msg.tool_calls), 1)
            self.assertEqual(msg.tool_calls[0].name, "write_file")
            self.assertEqual(msg.tool_calls[0].arguments, {"a": 1})
        finally:
            await client.aclose()
