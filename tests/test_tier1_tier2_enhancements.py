"""Offline regression tests for 0.9.0 Tier-1 and Tier-2 enhancements."""

import json
import os
import unicodedata
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, create_autospec, patch

from rich.console import Console

from hydra_code import cli, stats
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, TokenUsage, ToolCall
from hydra_code.codebase import SmartContext, build_repo_map, expand_at_mentions, extract_file_symbols
from hydra_code.config import Config, parse_config, save_config
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.leader import LeaderCollaborator
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import (
    RunCommandTool,
    ToolRegistry,
    extract_command_prefix,
    get_default_tools,
    get_session_allow_scope,
    is_readonly_command,
)
from hydra_code.ui import console as ui_console, ui


def reply(content=None, *calls, usage=None):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls), usage=usage)


def make_agent(role, *responses):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = list(responses)
    return ModelAgent(role, role.value, client), client.chat_stream


class AtMentionsTests(IsolatedAsyncioTestCase):
    async def test_expand_mentions_files_dirs_binary_traversal_and_chat_injection(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            (base / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
            (base / "sub").mkdir()
            (base / "sub" / "a.txt").write_text("ok", encoding="utf-8")
            (base / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
            (base / "big.txt").write_text("x" * 2000, encoding="utf-8")

            text = "请看 @app.py、@sub 和 @bin.dat，忽略 @dataclass 与 user@example.com，以及 @../../secret.txt"
            expanded, attached = expand_at_mentions(text, base, max_file_chars=500, max_total_chars=800)
            self.assertIn("<attached_context>", expanded)
            self.assertIn("def hello():", expanded)
            self.assertIn("a.txt", expanded)
            self.assertNotIn("secret.txt</file>", expanded)
            attached_map = dict(attached)
            self.assertIn("app.py", attached_map)
            self.assertIn("sub/", attached_map)
            self.assertEqual(attached_map["bin.dat"], "跳过二进制")

            # 截断预算生效
            exp_big, meta_big = expand_at_mentions("@big.txt", base, max_file_chars=100, max_total_chars=120)
            self.assertIn("已按上下文预算截断", exp_big)
            self.assertIn("已截断", meta_big[0][1])

            # 中文逗号、问号与感叹号后均应正常展开
            for prompt_text in ("请检查，@app.py", "真的吗？@app.py", "完成！@app.py"):
                exp_punct, meta_punct = expand_at_mentions(prompt_text, base, max_file_chars=200, max_total_chars=400)
                self.assertIn('<file path="app.py">', exp_punct)
                self.assertIn("app.py", dict(meta_punct))

            # CLI HydraCompleter 同步识别中文标点后的 @ 补全并忽略邮箱
            from hydra_code.input_handler import HydraCompleter
            completer = HydraCompleter(base, Config())
            for text_before in ("请检查，@app", "真的吗？@app", "完成！@app"):
                items = [name for name, _, _ in completer.iter_suggestions(text_before)]
                self.assertIn("app.py", items)
            self.assertEqual(completer.iter_suggestions("user@example.com"), [])

            # 与 ChatSession.process_message 集成
            with patch("hydra_code.memory._get_encoder") as enc, redirect_stdout(StringIO()):
                enc.return_value.encode.side_effect = list
                session = ChatSession(Config(auto_approve=True), str(base), interactive=False)
                fast, stream = make_agent(ModelRole.FAST, reply("已看到 hello"))
                session.coordinator.agents[ModelRole.FAST] = fast
                session.set_mode("fast")
                await session.process_message("解释 @app.py")
                sent_user = [m.content for m in stream.await_args.kwargs["messages"] if m.role == Role.USER][-1]
                self.assertIn("def hello():", sent_user)
                self.assertEqual(session.last_response, "已看到 hello")


class RepoMapTests(TestCase):
    def test_extracts_python_and_other_lang_symbols_respects_budget_and_skips_bad_files(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            (base / "main.py").write_text(
                "class Service:\n"
                "    def __init__(self, cfg):\n        pass\n"
                "    def run(self, x):\n        return x\n"
                "    def _private(self):\n        pass\n\n"
                "async def fetch_data(url, timeout=10):\n    return url\n",
                encoding="utf-8",
            )
            (base / "broken.py").write_text("def oops(:\n", encoding="utf-8")
            (base / "web.ts").write_text(
                "export interface User { id: string }\n"
                "export class Client {}\n"
                "export async function loadUser() {}\n",
                encoding="utf-8",
            )
            (base / "srv.go").write_text("type Server struct{}\nfunc (s *Server) Start() {}\n", encoding="utf-8")
            (base / "huge.py").write_text("def big(): pass\n" * 10000, encoding="utf-8")
            (base / "raw.py").write_bytes(b"\x00\x01\x02")

            py_syms = extract_file_symbols(base / "main.py")
            self.assertTrue(any("class Service (__init__, run)" in s for s in py_syms))
            self.assertTrue(any("async def fetch_data(url, timeout)" in s for s in py_syms))
            self.assertEqual(extract_file_symbols(base / "broken.py"), [])
            self.assertEqual(extract_file_symbols(base / "huge.py"), [])
            self.assertEqual(extract_file_symbols(base / "raw.py"), [])
            self.assertTrue(any("interface User" in s for s in extract_file_symbols(base / "web.ts")))
            self.assertTrue(any("func Start" in s for s in extract_file_symbols(base / "srv.go")))

            ctx = SmartContext(base)
            ctx.scan()
            lightweight = ctx.get_lightweight_context()
            self.assertIn("## 代码符号索引", lightweight)
            self.assertIn("Service", lightweight)
            self.assertIn("loadUser", lightweight)

            repo_map_small = build_repo_map(base, ctx.files, max_chars=80)
            self.assertLessEqual(len(repo_map_small), 120)


class FineGrainedPermissionsAndOptimisticLockTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        self.registry = ToolRegistry(auto_approve=False)
        for tool in get_default_tools():
            self.registry.register(tool)

    async def test_readonly_commands_and_prefix_session_allow(self):
        self.assertTrue(is_readonly_command("git status"))
        self.assertTrue(is_readonly_command("git diff --stat"))
        self.assertTrue(is_readonly_command("git log -n 5"))
        self.assertTrue(is_readonly_command("git branch --show-current"))
        self.assertTrue(is_readonly_command("python --version"))
        self.assertTrue(is_readonly_command("python -V"))
        self.assertFalse(is_readonly_command("python -v"))
        self.assertFalse(is_readonly_command("python -V extra"))
        self.assertFalse(is_readonly_command("git status && rm -rf x"))
        self.assertFalse(is_readonly_command("git diff > out.txt"))
        self.assertFalse(is_readonly_command("git branch feature-x"))
        self.assertFalse(is_readonly_command("git diff --output=patch.diff"))
        self.assertFalse(is_readonly_command("pytest tests/"))

        self.assertEqual(extract_command_prefix("pytest tests/a.py"), "pytest")
        self.assertEqual(extract_command_prefix("python -m unittest discover"), "python -m unittest")
        self.assertEqual(extract_command_prefix("git fetch origin"), "git fetch")
        self.assertEqual(extract_command_prefix("echo hi && echo bye"), "")
        self.assertIn("命令「pytest *」", get_session_allow_scope("run_command", {"command": "pytest a.py"})[1])

        buf = StringIO()
        with (
            redirect_stdout(buf),
            patch.object(RunCommandTool, "_run_single_command", return_value=(0, "ok")) as run,
            patch("sys.stdin", StringIO("a\n\n")),
        ):
            r_ro = await self.registry.execute(
                ToolCall("ro", "run_command", {"command": "git status"}), str(self.root), "fast"
            )
            r_p1 = await self.registry.execute(
                ToolCall("p1", "run_command", {"command": "pytest tests/a.py"}), str(self.root), "fast"
            )
            r_p2 = await self.registry.execute(
                ToolCall("p2", "run_command", {"command": "pytest tests/b.py"}), str(self.root), "fast"
            )
            r_other = await self.registry.execute(
                ToolCall("o1", "run_command", {"command": "npm test"}), str(self.root), "fast"
            )

        self.assertTrue(r_ro.success and r_p1.success and r_p2.success and r_other.success)
        self.assertEqual(run.await_count, 4)
        out = buf.getvalue()
        # git status 免确认，pytest 第二次免确认，npm test 重新弹确认且提示包含 pytest * 范围
        self.assertEqual(out.count("[Y/a/n]"), 2)
        self.assertIn("pytest *", out)
        self.assertIn("npm test *", out)

    async def test_optimistic_lock_rejects_external_stale_write_until_reread(self):
        self.registry.auto_approve = True
        target = self.root / "doc.txt"
        target.write_text("v1\n", encoding="utf-8")

        with redirect_stdout(StringIO()):
            r_read = await self.registry.execute(
                ToolCall("r1", "read_file", {"file_path": "doc.txt"}), str(self.root), "fast"
            )
            self.assertTrue(r_read.success)

            # 模拟外部进程修改文件（确保 mtime_ns 与内容同时变化）
            target.write_text("v2-external\n", encoding="utf-8")
            st = target.stat()
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

            r_stale_edit = await self.registry.execute(
                ToolCall("e1", "edit_file", {"file_path": "doc.txt", "old_content": "v1", "new_content": "v3"}),
                str(self.root),
                "fast",
            )
            self.assertFalse(r_stale_edit.success)
            self.assertIn("重新调用 read_file", r_stale_edit.error)

            r_stale_write = await self.registry.execute(
                ToolCall("w1", "write_file", {"file_path": "doc.txt", "content": "blind"}),
                str(self.root),
                "fast",
            )
            self.assertFalse(r_stale_write.success)
            self.assertEqual(target.read_text(encoding="utf-8"), "v2-external\n")

            # 重新读取后允许编辑，且连续写入刷新快照不会误报
            await self.registry.execute(
                ToolCall("r2", "read_file", {"file_path": "doc.txt"}), str(self.root), "fast"
            )
            r_ok_edit = await self.registry.execute(
                ToolCall("e2", "edit_file", {"file_path": "doc.txt", "old_content": "v2-external", "new_content": "v3"}),
                str(self.root),
                "fast",
            )
            r_ok_write = await self.registry.execute(
                ToolCall("w2", "write_file", {"file_path": "doc.txt", "content": "v4\n"}),
                str(self.root),
                "fast",
            )
            self.assertTrue(r_ok_edit.success and r_ok_write.success)
            self.assertEqual(target.read_text(encoding="utf-8"), "v4\n")


class PlanModeTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        enc = patch("hydra_code.memory._get_encoder")
        enc.start().return_value.encode.side_effect = list
        self.addCleanup(enc.stop)

    async def test_plan_mode_blocks_writes_filters_leader_and_restores_flag(self):
        registry = ToolRegistry(auto_approve=True)
        for tool in get_default_tools():
            registry.register(tool)
        registry.plan_mode = True

        self.assertEqual(
            {d.name for d in registry.get_all_definitions()},
            {"read_file", "list_directory", "search_files", "search_code", "get_file_info", "todo_write", "check_command"},
        )
        with redirect_stdout(StringIO()):
            blocked = await registry.execute(
                ToolCall("w", "write_file", {"file_path": "a.txt", "content": "no"}), str(self.root), "opus"
            )
        self.assertFalse(blocked.success)
        self.assertIn("只读规划模式", blocked.error)

        # Leader 在规划模式下仅开放本地只读 + ask_user + finish_task
        opus, opus_stream = make_agent(
            ModelRole.OPUS,
            reply(None, ToolCall("fin", "finish_task", {"summary": "PLAN_ONLY"})),
        )
        fast, _ = make_agent(ModelRole.FAST)
        leader = LeaderCollaborator(
            {ModelRole.OPUS: opus, ModelRole.FAST: fast}, registry, str(self.root), interactive=False
        )
        with redirect_stdout(StringIO()):
            out = await leader.execute("设计方案")
        self.assertEqual(out, "PLAN_ONLY")
        tool_names = {t.name for t in opus_stream.await_args.kwargs["tools"]}
        self.assertNotIn("delegate_task", tool_names)
        self.assertNotIn("take_over", tool_names)
        self.assertNotIn("write_file", tool_names)
        self.assertIn("ask_user", tool_names)
        self.assertIn("finish_task", tool_names)

        # ChatSession.generate_plan 临时进入规划态并在结束后恢复原值
        session = ChatSession(Config(auto_approve=True), str(self.root), interactive=False)
        self.assertFalse(session.plan_mode)
        opus2, s2 = make_agent(
            ModelRole.OPUS,
            reply(None, ToolCall("w", "write_file", {"file_path": "x.txt", "content": "no"})),
            reply("## 方案\n1. 先调研"),
        )
        session.coordinator.agents[ModelRole.OPUS] = opus2
        with redirect_stdout(StringIO()):
            plan_text = await session.generate_plan("重构架构")
        self.assertIn("方案", plan_text)
        self.assertFalse(session.plan_mode)
        self.assertFalse((self.root / "x.txt").exists())
        self.assertNotIn("write_file", {t.name for t in s2.await_args_list[0].kwargs["tools"]})

    async def test_ui_confirm_plan_execution_and_no_ambiguous_chars(self):
        box_chars = set("┌┐└┘├┤┬┴┼─│╭╮╰╯")
        buf = StringIO()
        with (
            patch.object(ui_console, "input", side_effect=["", "n", "补充单元测试"]),
            patch.object(
                ui_console,
                "print",
                side_effect=lambda *a, **k: Console(file=buf, width=100, force_terminal=False).print(*a, **k),
            ),
        ):
            self.assertEqual(await ui.confirm_plan_execution("方案“A”"), ("execute", ""))
            self.assertEqual(await ui.confirm_plan_execution("方案“B”"), ("cancel", ""))
            self.assertEqual(await ui.confirm_plan_execution("方案“C”"), ("revise", "补充单元测试"))
        for line in buf.getvalue().splitlines():
            bad = [ch for ch in line if ch not in box_chars and ord(ch) >= 128 and unicodedata.east_asian_width(ch) == "A"]
            self.assertEqual(bad, [], f"规划确认框含歧义宽度字符 {bad}: {line!r}")


class CompactConversationTests(IsolatedAsyncioTestCase):
    async def test_compact_prefers_fast_model_focus_and_local_fallback(self):
        with TemporaryDirectory() as root, patch("hydra_code.memory._get_encoder") as enc, redirect_stdout(StringIO()):
            enc.return_value.encode.side_effect = list
            session = ChatSession(Config(auto_approve=True), root, interactive=False)
            ok_short, msg_short = await session.compact_conversation()
            self.assertFalse(ok_short)
            self.assertIn("无需压缩", msg_short)

            fast, fast_stream = make_agent(ModelRole.FAST, reply("精炼摘要：保留鉴权改造"))
            opus, opus_stream = make_agent(ModelRole.OPUS)
            session.coordinator.agents = {ModelRole.FAST: fast, ModelRole.OPUS: opus}
            session.messages.append(Message(Role.USER, "需求一：" + "a" * 300))
            session.messages.append(Message(Role.ASSISTANT, "回复一：" + "b" * 300))
            session.messages.append(Message(Role.USER, "需求二"))
            session.messages.append(Message(Role.ASSISTANT, "回复二"))

            ok, msg = await session.compact_conversation(focus="鉴权改造")
            self.assertTrue(ok)
            self.assertIn("fast 模型", msg)
            self.assertEqual(fast_stream.await_count, 1)
            self.assertEqual(opus_stream.await_count, 0)
            self.assertIn("鉴权改造", fast_stream.await_args.kwargs["messages"][1].content)
            self.assertEqual(len(session.messages), 3)
            self.assertEqual(session.messages[1].role, Role.USER)
            self.assertIn("精炼摘要", session.messages[1].content)
            self.assertEqual(session.messages[2].role, Role.ASSISTANT)

            # 模型报错时回退到本地规则摘要
            fast_err, _ = make_agent(ModelRole.FAST, RuntimeError("offline"))
            session.coordinator.agents = {ModelRole.FAST: fast_err}
            session.messages.append(Message(Role.USER, "新问题"))
            session.messages.append(Message(Role.ASSISTANT, "新答复"))
            ok_fb, msg_fb = await session.compact_conversation()
            self.assertTrue(ok_fb)
            self.assertIn("本地规则", msg_fb)


class PricingSessionStatsAndJsonOutputTests(IsolatedAsyncioTestCase):
    def test_pricing_config_roundtrip_cost_calculation_and_session_accumulation(self):
        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            cfg = parse_config({
                "models": {
                    "m-fast": {
                        "api_key_ref": "env:HYDRA_TEST_KEY",
                        "base_url": "https://test.invalid",
                        "model_name": "fast-m",
                        "input_price_per_1m": 1.0,
                        "output_price_per_1m": 2.0,
                        "cached_price_per_1m": 0.2,
                        "currency": "USD",
                    },
                    "m-plain": {
                        "api_key_ref": "env:HYDRA_TEST_KEY",
                        "base_url": "https://test.invalid",
                        "model_name": "plain-m",
                    },
                },
                "roles": {"fast": "m-fast", "pro": "m-plain"},
            })
            self.assertIsNotNone(cfg.get_role_pricing("fast"))
            self.assertIsNone(cfg.get_role_pricing("pro"))
            save_config(cfg)
            saved = (Path(root) / ".hydra-code").read_text(encoding="utf-8")
            self.assertIn("input_price_per_1m: 1.0", saved)

            stats.reset_session_stats()
            stats.configure_pricing(cfg.get_all_role_pricing())
            stats.record_call("fast")
            # 1000 prompt (其中 400 缓存命中 -> 600 按 1.0/M + 400 按 0.2/M) + 500 completion (2.0/M)
            # = (600 + 80 + 1000) / 1e6 = 0.00168
            stats.record_usage("fast", TokenUsage(prompt_tokens=1000, completion_tokens=500, cached_tokens=400))
            self.assertAlmostEqual(stats.get_stats().estimate_cost()["USD"], 0.00168, places=6)

            stats.reset_stats()
            stats.record_call("fast")
            stats.record_usage("fast", TokenUsage(prompt_tokens=1000, completion_tokens=0, cached_tokens=0))
            self.assertEqual(stats.get_stats().total_calls, 1)
            self.assertEqual(stats.get_session_stats().total_calls, 2)
            combined = stats.get_combined_summary()
            self.assertIn("【本轮】", combined)
            self.assertIn("【本会话累计】", combined)
            self.assertIn("估算费用: USD", combined)
            stats.configure_pricing({})
            stats.reset_session_stats()

    def test_cli_output_format_json_and_interactive_rejection(self):
        with (
            TemporaryDirectory() as root,
            patch.object(Path, "home", return_value=Path(root)),
            patch.object(os, "environ", os.environ | {"HYDRA_TEST_KEY": "test-key"}),
        ):
            cfg = parse_config({
                "working_directory": root,
                "single_model_mode": True,
                "roles": {"fast": "m1"},
                "models": {
                    "m1": {
                        "api_key_ref": "env:HYDRA_TEST_KEY",
                        "base_url": "https://test.invalid",
                        "model_name": "m1",
                        "input_price_per_1m": 1.0,
                        "output_price_per_1m": 2.0,
                    }
                },
            })
            cli.save_config(cfg)

            async def fake_process(session, prompt):
                stats.record_call("fast")
                stats.record_usage("fast", TokenUsage(1000, 500, 0))
                session.work_history.add_file_created("out.py")
                session.last_response = "JSON_OK_REPLY"
                ui_console.print("不应出现在 JSON stdout 的装饰文本")

            out_buf = StringIO()
            with (
                patch("sys.argv", ["hydra", "--output-format", "json", "执行任务"]),
                patch("sys.stdin", StringIO("")),
                patch("sys.stdout", out_buf),
                patch("hydra_code.orchestration.coordinator.create_client"),
                patch.object(cli.ChatSession, "process_message", fake_process),
            ):
                cli.main()
            self.assertFalse(ui_console.quiet)
            payload = json.loads(out_buf.getvalue().strip())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["response"], "JSON_OK_REPLY")
            self.assertEqual(payload["files_created"], ["out.py"])
            self.assertEqual(payload["stats"]["total_tokens"], 1500)
            self.assertAlmostEqual(payload["stats"]["estimated_cost"]["USD"], 0.002, places=6)

            # 无 prompt 交互模式下传 --output-format json 拒绝并返回退出码 2
            with (
                patch("sys.argv", ["hydra", "--output-format", "json"]),
                patch("sys.stdin", StringIO("")),
                redirect_stdout(StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    cli.main()
            self.assertEqual(ctx.exception.code, 2)
