"""第二批工程改进回归测试：Token 窗口与自动压缩、超长输出落盘分页、ripgrep 与分页、批量编辑、后台长任务与 Azure api_version。"""

import json
import os
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, create_autospec, patch

from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.config import (
    Config,
    create_sample_config,
    infer_context_window,
    parse_config,
    save_config,
)
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.roles import ModelRole
from hydra_code.tools import (
    READ_ONLY_TOOLS,
    BackgroundJobManager,
    CheckCommandTool,
    EditFileTool,
    ReadFileTool,
    RunCommandTool,
    SearchCodebaseTool,
    StopCommandTool,
    Tool,
    ToolRegistry,
    ToolResult,
    WriteFileTool,
    assess_tool_risk,
    get_default_tools,
)
from hydra_code.ui import ui


def _reply(content=None):
    return Message(role=Role.ASSISTANT, content=content)


def _make_agent(role, *responses):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = list(responses)
    return ModelAgent(role, role.value, client), client.chat_stream


class ContextWindowAndAutoCompactTests(IsolatedAsyncioTestCase):
    def test_infer_context_window_and_config_precedence(self):
        self.assertEqual(infer_context_window("deepseek-chat"), 256_000)
        self.assertEqual(infer_context_window("claude-sonnet-4"), 256_000)
        self.assertEqual(infer_context_window("gemini-2.5-pro"), 256_000)
        self.assertEqual(infer_context_window("gpt-4"), 256_000)
        self.assertEqual(infer_context_window("gpt-3.5-turbo"), 256_000)
        self.assertEqual(infer_context_window("unknown-custom"), 256_000)
        self.assertEqual(infer_context_window(None), 256_000)

        cfg = parse_config({
            "auto_compact": False,
            "models": {
                "big": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "deepseek-chat"},
                "override": {
                    "api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid",
                    "model_name": "unknown-custom", "context_window": 64000,
                },
            },
            "roles": {
                "fast": "big",
                "pro": "override",
                "sonnet": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "gpt-4o", "context_window": 16000},
            },
        })
        self.assertFalse(cfg.auto_compact)
        self.assertEqual(cfg.get_role_context_window("fast"), 256_000)
        self.assertEqual(cfg.get_role_context_window("pro"), 64_000)
        self.assertEqual(cfg.get_role_context_window("sonnet"), 16_000)

    async def test_128k_keeps_long_history_while_8k_trims_and_auto_compact_triggers(self):
        with TemporaryDirectory() as root, patch("hydra_code.memory._get_encoder") as enc:
            # 1 token per char for deterministic budget verification
            enc.return_value.encode.side_effect = list

            cfg_128k = parse_config({
                "single_model_mode": True,
                "default_work_mode": "fast",
                "models": {"d": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "deepseek-chat"}},
                "roles": {"fast": "d"},
            })
            sess_big = ChatSession(cfg_128k, root, interactive=False)
            sess_big.messages.append(Message(Role.USER, "OLD_BIG " + "x" * 26000))
            sess_big.messages.append(Message(Role.ASSISTANT, "old big reply"))
            sess_big.messages.append(Message(Role.USER, "latest"))
            compact_big = sess_big._get_compact_messages()
            self.assertTrue(any("OLD_BIG" in (m.content or "") for m in compact_big))

            cfg_8k = parse_config({
                "single_model_mode": True,
                "default_work_mode": "fast",
                "auto_compact": True,
                "models": {"s": {"api_key_ref": "env:HYDRA_TEST_KEY", "base_url": "https://test.invalid", "model_name": "gpt-4", "context_window": 8192}},
                "roles": {"fast": "s"},
            })
            sess_small = ChatSession(cfg_8k, root, interactive=False)
            sess_small.messages.append(Message(Role.USER, "OLD_SMALL " + "y" * 5000))
            sess_small.messages.append(Message(Role.ASSISTANT, "old small reply"))
            sess_small.messages.append(Message(Role.USER, "latest small"))
            compact_small = sess_small._get_compact_messages()
            self.assertFalse(any("OLD_SMALL" in (m.content or "") for m in compact_small))

            # 非交互单次模式不在回合末浪费额外压缩调用
            fast_ni, _ = _make_agent(ModelRole.FAST, _reply("done-ni"))
            sess_small.coordinator.agents = {ModelRole.FAST: fast_ni}
            sess_small.messages.append(Message(Role.ASSISTANT, "a" * 1000))
            with patch.object(sess_small, "compact_conversation", AsyncMock(return_value=(True, "ok"))) as ni_cmp:
                with redirect_stdout(StringIO()):
                    await sess_small._process_single_model()
            ni_cmp.assert_not_awaited()

            # 交互模式达到预算 80% 时自动触发 compact_conversation
            sess_small.interactive = True
            fast_auto, _ = _make_agent(ModelRole.FAST, _reply("done"))
            sess_small.coordinator.agents = {ModelRole.FAST: fast_auto}
            with patch.object(sess_small, "compact_conversation", AsyncMock(return_value=(True, "ok"))) as auto_cmp:
                with redirect_stdout(StringIO()):
                    await sess_small._process_single_model()
            auto_cmp.assert_awaited_once()

            # auto_compact=False 时即使交互模式也不自动压缩
            sess_small.config.auto_compact = False
            fast_no, _ = _make_agent(ModelRole.FAST, _reply("done2"))
            sess_small.coordinator.agents = {ModelRole.FAST: fast_no}
            buf = StringIO()
            with patch.object(sess_small, "compact_conversation", AsyncMock(return_value=(True, "ok"))) as no_cmp:
                with redirect_stdout(buf):
                    await sess_small._process_single_model()
            no_cmp.assert_not_awaited()
            self.assertIn("/compact", buf.getvalue())


class ToolOutputSpillTests(IsolatedAsyncioTestCase):
    async def test_large_output_spills_to_disk_readable_but_not_writable_and_cleaned(self):
        with TemporaryDirectory() as root:
            registry = ToolRegistry(auto_approve=True, interactive=False)
            lines = [f"line-{i:04d} payload" for i in range(1, 601)]
            big_text = "\n".join(lines)

            class BigOutputTool(Tool):
                name = "big_tool"
                description = "produce big output"

                def get_definition(self):
                    raise NotImplementedError

                async def execute(self, arguments, working_dir):
                    return ToolResult(True, big_text)

            registry.register(BigOutputTool())
            registry.register(ReadFileTool())
            registry.register(WriteFileTool())
            registry.register(EditFileTool())

            res = await registry.execute(ToolCall("big-1", "big_tool", {}), root, role="fast")
            spill_path_str = res.metadata.get("spill_path")
            self.assertTrue(spill_path_str)
            spill_path = Path(spill_path_str)
            self.assertTrue(spill_path.exists())

            msg = res.to_message("big-1")
            self.assertIn("line-0001", msg.content)
            self.assertIn("line-0600", msg.content)
            self.assertIn(spill_path_str, msg.content)
            self.assertIn("read_file", msg.content)

            page = await ReadFileTool().execute(
                {"file_path": spill_path_str, "offset": 300, "limit": 5}, root
            )
            self.assertTrue(page.success)
            self.assertIn("line-0300", page.output)

            blocked_w = await WriteFileTool().execute(
                {"file_path": spill_path_str, "content": "hack"}, root
            )
            blocked_e = await EditFileTool().execute(
                {"file_path": spill_path_str, "old_content": "line-0001", "new_content": "bad"}, root
            )
            self.assertFalse(blocked_w.success)
            self.assertFalse(blocked_e.success)

            await registry.aclose()
            self.assertFalse(spill_path.exists())
            blocked_after = await ReadFileTool().execute({"file_path": spill_path_str}, root)
            self.assertFalse(blocked_after.success)


class SearchRipgrepAndPaginationTests(IsolatedAsyncioTestCase):
    async def test_ripgrep_path_python_fallback_pagination_and_gbk_chinese(self):
        with TemporaryDirectory() as root:
            base = Path(root)
            f = base / "many.py"
            f.write_text("\n".join(f"HIT_{i} = {i}" for i in range(12)) + "\n", encoding="utf-8")
            gbk_f = base / "cn_gbk.py"
            gbk_f.write_bytes("# 中文关键字测试\n".encode("gbk"))

            tool = SearchCodebaseTool()
            # Python 回退路径分页
            with patch("hydra_code.tools.codebase_tools._find_trusted_rg", return_value=None):
                p1 = await tool.execute({"pattern": "HIT_", "max_matches": 5, "offset": 0}, root)
                p2 = await tool.execute({"pattern": "HIT_", "max_matches": 5, "offset": 5}, root)
                cn = await tool.execute({"pattern": "中文关键字"}, root)
            self.assertIn("HIT_0", p1.output)
            self.assertIn("offset=5", p1.output)
            self.assertIn("HIT_5", p2.output)
            self.assertIn("offset=10", p2.output)
            self.assertIn("cn_gbk.py", cn.output)

            # Ripgrep 路径（构造 rg --json 输出验证解析、边界检查与分页）
            rg_events = [
                {"type": "begin", "data": {"path": {"text": str(f)}}},
                {"type": "match", "data": {"line_number": 1, "lines": {"text": "HIT_0 = 0\n"}}},
                {"type": "match", "data": {"line_number": 2, "lines": {"text": "HIT_1 = 1\n"}}},
                {"type": "match", "data": {"line_number": 3, "lines": {"text": "HIT_2 = 2\n"}}},
                {"type": "end", "data": {}},
            ]
            raw_rg = ("\n".join(json.dumps(e) for e in rg_events) + "\n").encode("utf-8")

            class _FakeStdout:
                def __init__(self, data: bytes):
                    self._lines = data.splitlines(keepends=True)

                async def readline(self):
                    return self._lines.pop(0) if self._lines else b""

            class _FakeProc:
                returncode = 0
                stdout = _FakeStdout(raw_rg)

                async def wait(self):
                    return 0

            with (
                patch("hydra_code.tools.codebase_tools._find_trusted_rg", return_value="rg"),
                patch("hydra_code.tools.codebase_tools.asyncio.create_subprocess_exec", AsyncMock(return_value=_FakeProc())) as spawn,
            ):
                rg_res = await tool.execute({"pattern": "HIT_", "max_matches": 2, "offset": 1}, root)
            spawn.assert_awaited_once()
            self.assertTrue(rg_res.success)
            self.assertIn(">>>     2: HIT_1", rg_res.output)
            self.assertIn(">>>     3: HIT_2", rg_res.output)
            self.assertNotIn(">>>     1: HIT_0", rg_res.output)


class EditFileBatchTests(IsolatedAsyncioTestCase):
    async def test_atomic_multi_edit_and_preview(self):
        with TemporaryDirectory() as root:
            target = Path(root) / "app.py"
            original = "A = 1\nB = 2\nC = 3\n"
            target.write_bytes(original.encode("gbk"))
            tool = EditFileTool()

            bad = await tool.execute(
                {
                    "file_path": str(target),
                    "edits": [
                        {"old_content": "A = 1", "new_content": "A = 10"},
                        {"old_content": "NO_SUCH_LINE", "new_content": "X = 9"},
                    ],
                },
                root,
            )
            self.assertFalse(bad.success)
            self.assertEqual(target.read_bytes(), original.encode("gbk"))

            ok = await tool.execute(
                {
                    "file_path": str(target),
                    "edits": [
                        {"old_content": "A = 1", "new_content": "A = 10"},
                        {"old_content": "C = 3", "new_content": "C = 30"},
                    ],
                },
                root,
            )
            self.assertTrue(ok.success)
            self.assertEqual(target.read_bytes(), "A = 10\nB = 2\nC = 30\n".encode("gbk"))

            buf = StringIO()
            with redirect_stdout(buf), patch.object(ui, "print_confirm", return_value=True):
                ui._ask_tool("fast", "edit_file", {
                    "file_path": str(target),
                    "edits": [
                        {"old_content": "A = 10", "new_content": "A = 20"},
                        {"old_content": "C = 30", "new_content": "C = 40"},
                    ],
                }, root)
            rendered = buf.getvalue()
            self.assertIn("批量编辑段数：2", rendered)
            self.assertIn("第 1 处", rendered)
            self.assertIn("第 2 处", rendered)


class BackgroundCommandTests(IsolatedAsyncioTestCase):
    async def test_background_start_check_stop_cleanup_and_risk(self):
        self.assertIn("check_command", READ_ONLY_TOOLS)
        names = [t.name for t in get_default_tools()]
        self.assertIn("check_command", names)
        self.assertIn("stop_command", names)

        risk, _ = assess_tool_risk("run_command", {"command": "git status", "background": True}, ".")
        self.assertEqual(risk, "standard")

        with TemporaryDirectory() as root:
            mgr = BackgroundJobManager()
            run_tool = RunCommandTool(mgr)
            check_tool = CheckCommandTool(mgr)
            stop_tool = StopCommandTool(mgr)
            registry = ToolRegistry(auto_approve=True)
            registry.register(run_tool)
            registry.register(check_tool)
            registry.register(stop_tool)

            short_cmd = f'"{sys.executable}" -c "print(\'bg-ok\')"'
            started = await run_tool.execute({"command": short_cmd, "background": True}, root)
            self.assertTrue(started.success)
            job_id = started.metadata["job_id"]

            checked = await check_tool.execute({"job_id": job_id, "wait_seconds": 5}, root)
            self.assertTrue(checked.success)
            self.assertIn("exited", checked.output)
            self.assertIn("bg-ok", checked.output)

            long_cmd = f'"{sys.executable}" -c "import time; print(\'alive\', flush=True); time.sleep(30)"'
            long_started = await run_tool.execute({"command": long_cmd, "background": True}, root)
            long_id = long_started.metadata["job_id"]
            listed = await check_tool.execute({}, root)
            self.assertIn(long_id, listed.output)
            stopped = await stop_tool.execute({"job_id": long_id}, root)
            self.assertTrue(stopped.success)

            long2 = await run_tool.execute({"command": long_cmd, "background": True}, root)
            long2_id = long2.metadata["job_id"]
            await registry.aclose()
            after = await check_tool.execute({"job_id": long2_id}, root)
            self.assertIn("stopped", after.output)


class AzureProviderConfigTests(TestCase):
    def test_azure_api_version_and_sample_config_roundtrip(self):
        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            create_sample_config()
            sample_text = (Path(root) / ".hydra-code").read_text(encoding="utf-8")
            self.assertIn("provider", sample_text)
            self.assertIn("api_version", sample_text)
            self.assertIn("context_window", sample_text)

            cfg = parse_config({
                "auto_compact": False,
                "models": {
                    "az": {
                        "provider": "azure",
                        "api_key_ref": "env:HYDRA_TEST_KEY",
                        "base_url": "https://example.openai.azure.com",
                        "model_name": "dep",
                        "api_version": "2024-10-21",
                        "context_window": 128000,
                    }
                },
                "roles": {"fast": "az"},
            })
            save_config(cfg)
            reloaded = parse_config(__import__("yaml").safe_load((Path(root) / ".hydra-code").read_text(encoding="utf-8")))
            self.assertEqual(reloaded.get_role_api_version("fast"), "2024-10-21")
            self.assertEqual(reloaded.get_role_context_window("fast"), 128000)
            self.assertFalse(reloaded.auto_compact)

        with patch("hydra_code.clients.openai_compatible.AsyncAzureOpenAI") as azure_cls:
            client = OpenAICompatibleClient(
                "k", "https://example.openai.azure.com", "dep",
                provider="azure", api_version="2024-10-21",
            )
            self.assertEqual(client.api_version, "2024-10-21")
            azure_cls.assert_called_once()
            self.assertEqual(azure_cls.call_args.kwargs["api_version"], "2024-10-21")
