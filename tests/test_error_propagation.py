"""Offline end-to-end regression tests for single-owner error propagation and exit/JSON parity."""

import json
import os
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import create_autospec, patch

from hydra_code import cli
from hydra_code.chat import ChatSession
from hydra_code.clients import Message, OpenAICompatibleClient, Role, ToolCall
from hydra_code.config import Config
from hydra_code.orchestration.coordinator import ModelAgent
from hydra_code.orchestration.parallel import ParallelCollaborator
from hydra_code.orchestration.roles import ModelRole


def reply(content=None, *calls):
    return Message(role=Role.ASSISTANT, content=content, tool_calls=list(calls))


def make_agent(role, *responses):
    client = create_autospec(OpenAICompatibleClient, instance=True, spec_set=True)
    client.chat_stream.side_effect = list(responses)
    return ModelAgent(role, role.value, client), client.chat_stream


class ErrorPropagationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        # 仅恢复本测试修改的变量。Windows 上重建整个环境会让子进程丢失空值的 Git 配置。
        old_home = os.environ.get("HYDRA_HOME")
        os.environ["HYDRA_HOME"] = str(self.root / ".hydra-home")
        if old_home is None:
            self.addCleanup(os.environ.pop, "HYDRA_HOME", None)
        else:
            self.addCleanup(os.environ.__setitem__, "HYDRA_HOME", old_home)
        enc = patch("hydra_code.memory._get_encoder")
        enc.start().return_value.encode.side_effect = list
        self.addCleanup(enc.stop)

    async def run_cli_json(self, mode, agents, prompt, *, max_turns=None, leader_role=None):
        cfg = Config(auto_approve=True, single_model_mode=(mode in ("fast", "pro", "sonnet", "opus")), default_work_mode=mode)
        session = ChatSession(cfg, str(self.root), max_turns=max_turns, interactive=False)
        session.coordinator.agents = dict(agents)
        session.set_mode(mode, leader_role=leader_role)
        out = StringIO()
        with (
            patch.object(cli, "_create_session", return_value=session),
            patch("sys.stdout", out),
        ):
            code = await cli._run_once(
                cfg, self.root, True, prompt, max_turns=max_turns, output_format="json"
            )
        payload = json.loads(out.getvalue().strip())
        return code, payload, session

    async def test_leader_api_error_max_turns_loop_halt_and_error_prefixed_success(self):
        # 1. API 异常保留原始文案，退出码 1、ok=false
        opus_err, _ = make_agent(ModelRole.OPUS, RuntimeError("rate limit 429"))
        code, payload, _ = await self.run_cli_json("leader", {ModelRole.OPUS: opus_err}, "task")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("rate limit 429", payload["error"])

        # 2. 达到 max_turns 硬上限，退出码 1、ok=false
        opus_cap, _ = make_agent(
            ModelRole.OPUS,
            reply(None, ToolCall("l1", "list_directory", {"path": "."})),
            reply(None, ToolCall("l2", "get_file_info", {"file_path": "."})),
        )
        code, payload, _ = await self.run_cli_json(
            "leader", {ModelRole.OPUS: opus_cap}, "cap", max_turns=2
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("最大轮数", payload["error"])

        # 3. 环路停滞自动停止，退出码 1、ok=false
        same = ToolCall("dup", "list_directory", {"path": "."})
        opus_loop, _ = make_agent(
            ModelRole.OPUS, reply(None, same), reply(None, same), reply(None, same), reply(None, same)
        )
        code, payload, _ = await self.run_cli_json("leader", {ModelRole.OPUS: opus_loop}, "loop")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("循环或停滞", payload["error"])

        # 4. 合法答复即使以 "Error:" 开头仍判定为成功（不靠字符串前缀误判）
        opus_ok, _ = make_agent(
            ModelRole.OPUS,
            reply(None, ToolCall("fin", "finish_task", {"summary": "Error: 示例报错日志解释如下"})),
        )
        code, payload, _ = await self.run_cli_json("leader", {ModelRole.OPUS: opus_ok}, "解释报错")
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["error"])
        self.assertIn("Error: 示例报错日志解释如下", payload["response"])

        # 无可用模型
        code, payload, _ = await self.run_cli_json("leader", {}, "task")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("没有可用的模型", payload["error"])

        # 零动作连续空响应
        opus_empty, _ = make_agent(ModelRole.OPUS, reply(""), reply(""))
        code, payload, _ = await self.run_cli_json("leader", {ModelRole.OPUS: opus_empty}, "empty")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("未给出结果", payload["error"])

        # 子任务全失败后连续空响应仍应判为失败
        fast_down, _ = make_agent(ModelRole.FAST, RuntimeError("worker down"))
        opus_after_fail, _ = make_agent(
            ModelRole.OPUS,
            reply(
                None,
                ToolCall(
                    "d1",
                    "delegate_task",
                    {"task_description": "实现模块", "worker_role": "fast"},
                ),
            ),
            reply(""),
            reply(""),
        )
        code, payload, _ = await self.run_cli_json(
            "leader",
            {ModelRole.OPUS: opus_after_fail, ModelRole.FAST: fast_down},
            "delegate",
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("未给出结果", payload["error"])

    async def test_auto_paths_preserve_raw_error_and_distinguish_silent_tool_completion(self):
        # 1. Auto -> Leader 失败：coordinator.last_error 无损透传底层 Leader 原始错误
        fast_route_leader, _ = make_agent(
            ModelRole.FAST, reply('{"complexity":"moderate","strategy":"leader","domain":"coding"}')
        )
        opus_fail, _ = make_agent(ModelRole.OPUS, RuntimeError("upstream 503"))
        code, payload, session = await self.run_cli_json(
            "auto",
            {ModelRole.FAST: fast_route_leader, ModelRole.OPUS: opus_fail},
            "复杂改造",
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(session.last_error, session.coordinator.last_error)
        self.assertIn("upstream 503", payload["error"])
        self.assertNotIn("Error: Leader", payload["error"])

        # 2. Auto -> Parallel 架构设计失败：退出码 1、保留原始设计错误
        fast_route_par, _ = make_agent(
            ModelRole.FAST, reply('{"complexity":"complex","strategy":"parallel","domain":"coding"}')
        )
        opus_par_fail, _ = make_agent(ModelRole.OPUS, RuntimeError("quota exceeded"))
        code, payload, _ = await self.run_cli_json(
            "auto",
            {ModelRole.FAST: fast_route_par, ModelRole.OPUS: opus_par_fail},
            "多模块搭建",
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("quota exceeded", payload["error"])

        # 3. Auto -> Simple API 异常与零动作空响应为失败
        fast_err, _ = make_agent(
            ModelRole.FAST,
            reply('{"complexity":"simple","strategy":"single"}'),
            RuntimeError("timeout boom"),
        )
        code, payload, _ = await self.run_cli_json("auto", {ModelRole.FAST: fast_err}, "hi")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("timeout boom", payload["error"])

        fast_empty, _ = make_agent(
            ModelRole.FAST,
            reply('{"complexity":"simple","strategy":"single"}'),
            reply(None),
        )
        code, payload, _ = await self.run_cli_json("auto", {ModelRole.FAST: fast_empty}, "hi")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("空响应", payload["error"])

        # 4. Auto -> Simple 工具执行后次轮无额外文字属于静默完成，判定为成功
        (self.root / "note.txt").write_text("ok", encoding="utf-8")
        fast_silent, _ = make_agent(
            ModelRole.FAST,
            reply('{"complexity":"simple","strategy":"single"}'),
            reply(None, ToolCall("w1", "write_file", {"file_path": "done.txt", "content": "1"})),
            reply(None),
        )
        code, payload, _ = await self.run_cli_json("auto", {ModelRole.FAST: fast_silent}, "写 done.txt")
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["error"])
        self.assertTrue((self.root / "done.txt").exists())

        # Auto -> Simple 环路停滞
        same = ToolCall("dup", "list_directory", {"path": "."})
        fast_loop, _ = make_agent(
            ModelRole.FAST,
            reply('{"complexity":"simple","strategy":"single"}'),
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, same),
        )
        code, payload, _ = await self.run_cli_json("auto", {ModelRole.FAST: fast_loop}, "loop")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("循环或停滞", payload["error"])

        # Auto -> Simple 超最大轮数
        fast_cap, _ = make_agent(
            ModelRole.FAST,
            reply('{"complexity":"simple","strategy":"single"}'),
            reply(None, ToolCall("s1", "list_directory", {"path": "."})),
            reply(None, ToolCall("s2", "get_file_info", {"file_path": "."})),
        )
        code, payload, _ = await self.run_cli_json(
            "auto", {ModelRole.FAST: fast_cap}, "cap", max_turns=2
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("最大轮数", payload["error"])

    async def test_parallel_design_integration_failures_and_repaired_success(self):
        # 1. 架构设计失败
        opus_bad, _ = make_agent(ModelRole.OPUS, RuntimeError("design boom"))
        code, payload, _ = await self.run_cli_json("parallel", {ModelRole.OPUS: opus_bad}, "build")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("design boom", payload["error"])

        # 2. 整合阶段失败
        plan = {"modules": [{"name": "m1", "role": "fast", "target_files": ["m1.py"]}]}
        fast_ok, _ = make_agent(ModelRole.FAST, reply("m1 ok"))
        opus_int_bad, _ = make_agent(ModelRole.OPUS, reply(json.dumps(plan)), RuntimeError("integrate boom"))
        code, payload, _ = await self.run_cli_json(
            "parallel", {ModelRole.FAST: fast_ok, ModelRole.OPUS: opus_int_bad}, "build"
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("integrate boom", payload["error"])

        # 3. 单模块失败但经 _repair_module 修复并成功整合 -> 成功
        fast_bad, _ = make_agent(ModelRole.FAST, RuntimeError("worker transient"))
        opus_rep_ok, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("diagnosis"),
            reply("repaired module"),
            reply("Error: 已修复报告中的旧报错，全部通过"),
        )
        code, payload, _ = await self.run_cli_json(
            "parallel", {ModelRole.FAST: fast_bad, ModelRole.OPUS: opus_rep_ok}, "build"
        )
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["error"])

        # 无可用模型
        code, payload, _ = await self.run_cli_json("parallel", {}, "build")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("没有可用的模型", payload["error"])

        # 整合环路停滞
        same = ToolCall("dup", "list_directory", {"path": "."})
        fast_ok_loop, _ = make_agent(ModelRole.FAST, reply("m1 ok"))
        opus_int_loop, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply(None, same),
            reply(None, same),
            reply(None, same),
            reply(None, same),
        )
        code, payload, _ = await self.run_cli_json(
            "parallel", {ModelRole.FAST: fast_ok_loop, ModelRole.OPUS: opus_int_loop}, "build"
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("循环或停滞", payload["error"])

        # 整合超最大步数上限
        fast_ok_cap, _ = make_agent(ModelRole.FAST, reply("m1 ok"))
        opus_int_cap, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply(None, ToolCall("i1", "list_directory", {"path": "."})),
            reply(None, ToolCall("i2", "get_file_info", {"file_path": "."})),
        )
        with patch.object(ParallelCollaborator, "MAX_INTEGRATION_STEPS", 2):
            code, payload, _ = await self.run_cli_json(
                "parallel", {ModelRole.FAST: fast_ok_cap, ModelRole.OPUS: opus_int_cap}, "build"
            )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("最大步数", payload["error"])

        # 整合零动作空响应应判为失败
        fast_ok_empty, _ = make_agent(ModelRole.FAST, reply("m1 ok"))
        opus_int_empty, _ = make_agent(ModelRole.OPUS, reply(json.dumps(plan)), reply(None))
        code, payload, _ = await self.run_cli_json(
            "parallel", {ModelRole.FAST: fast_ok_empty, ModelRole.OPUS: opus_int_empty}, "build"
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("空响应", payload["error"])

        # 整合工具调用后次轮空响应视作静默完成
        fast_ok_silent, _ = make_agent(ModelRole.FAST, reply("m1 ok"))
        opus_int_silent, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply(None, ToolCall("w1", "write_file", {"file_path": "integrated.txt", "content": "ok"})),
            reply(None),
        )
        code, payload, _ = await self.run_cli_json(
            "parallel", {ModelRole.FAST: fast_ok_silent, ModelRole.OPUS: opus_int_silent}, "build"
        )
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["error"])
        self.assertTrue((self.root / "integrated.txt").exists())

        # Worker 失败且修复（API 失败）也失败，整合零写盘却声称成功时仍应判为失败
        fast_fail_mask, _ = make_agent(ModelRole.FAST, RuntimeError("worker crashed"))
        opus_repair_api_fail, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("diagnosis"),
            RuntimeError("repair api down"),
            reply("整合已完成，一切正常。"),
        )
        code, payload, _ = await self.run_cli_json(
            "parallel",
            {ModelRole.FAST: fast_fail_mask, ModelRole.OPUS: opus_repair_api_fail},
            "build",
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("m1", payload["error"])

        # Worker 失败且修复首轮返回空响应时不得误标修复成功
        fast_fail_empty_rep, _ = make_agent(ModelRole.FAST, RuntimeError("worker crashed"))
        opus_repair_empty, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("diagnosis"),
            reply(None),
            reply("整合已完成。"),
        )
        code, payload, _ = await self.run_cli_json(
            "parallel",
            {ModelRole.FAST: fast_fail_empty_rep, ModelRole.OPUS: opus_repair_empty},
            "build",
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("m1", payload["error"])

        # Worker 与修复均失败，但整合阶段真实写盘补救并总结时应视为成功
        fast_fail_salvage, _ = make_agent(ModelRole.FAST, RuntimeError("worker crashed"))
        opus_int_salvage, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("diagnosis"),
            reply(None),
            reply(None, ToolCall("w_fix", "write_file", {"file_path": "m1.py", "content": "x = 1"})),
            reply("已在整合阶段补写 m1.py。"),
        )
        code, payload, _ = await self.run_cli_json(
            "parallel",
            {ModelRole.FAST: fast_fail_salvage, ModelRole.OPUS: opus_int_salvage},
            "build",
        )
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["error"])
        self.assertTrue((self.root / "m1.py").exists())

        # Worker 正常返回以 Error: 开头的说明文案不应被误判为 API 失败
        fast_error_text, _ = make_agent(ModelRole.FAST, reply("Error: 旧日志示例说明完成"))
        opus_int_ok, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(plan)),
            reply("已整合模块说明。"),
        )
        code, payload, _ = await self.run_cli_json(
            "parallel",
            {ModelRole.FAST: fast_error_text, ModelRole.OPUS: opus_int_ok},
            "build",
        )
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["error"])

        # 双模块部分成功写入、另一模块与修复均失败且整合返回空响应 -> 退出码 1、保留已建文件记录
        two_plan = {
            "modules": [
                {"name": "p1", "role": "fast", "target_files": ["p1.py"]},
                {"name": "p2", "role": "pro", "target_files": ["p2.py"]},
            ],
            "execution_order": [["p1", "p2"]],
        }
        fast_write_p1, _ = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("w1", "write_file", {"file_path": "p1.py", "content": "a = 1\n"})),
            reply("p1 done"),
        )
        pro_fail_p2, _ = make_agent(ModelRole.PRO, RuntimeError("p2 boom"))
        opus_partial_empty_int, _ = make_agent(
            ModelRole.OPUS,
            reply(json.dumps(two_plan)),
            reply("diagnosis p2"),
            reply(None),
            reply(None),
        )
        code, payload, _ = await self.run_cli_json(
            "parallel",
            {
                ModelRole.FAST: fast_write_p1,
                ModelRole.PRO: pro_fail_p2,
                ModelRole.OPUS: opus_partial_empty_int,
            },
            "build two",
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"])
        self.assertTrue(any(p.endswith("p1.py") for p in payload["files_created"]))

    async def test_single_model_silent_completion_failures_and_no_stale_error(self):
        # 1. 工具成功执行后次轮空响应 -> 静默完成（成功）
        fast_silent, _ = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("w1", "write_file", {"file_path": "single.txt", "content": "ok"})),
            reply(None),
        )
        code, payload, _ = await self.run_cli_json(
            "fast", {ModelRole.FAST: fast_silent}, "write single.txt"
        )
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["error"])
        self.assertTrue((self.root / "single.txt").exists())

        cfg = Config(auto_approve=True, single_model_mode=True, default_work_mode="fast")

        # 2. 零动作空响应 -> 失败
        code, payload, _ = await self.run_cli_json("fast", {ModelRole.FAST: make_agent(ModelRole.FAST, reply(None))[0]}, "hi")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("空响应", payload["error"])

        # 3. 超 max_turns -> 失败
        fast_cap, _ = make_agent(
            ModelRole.FAST,
            reply(None, ToolCall("a", "list_directory", {"path": "."})),
            reply(None, ToolCall("b", "get_file_info", {"file_path": "."})),
        )
        code, payload, _ = await self.run_cli_json("fast", {ModelRole.FAST: fast_cap}, "cap", max_turns=2)
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("最大轮数", payload["error"])

        # 4. 同会话先失败后成功，不残留 last_error
        session2 = ChatSession(cfg, str(self.root), interactive=False)
        session2.coordinator.agents = {
            ModelRole.FAST: make_agent(ModelRole.FAST, RuntimeError("temp fail"), reply("recovered ok"))[0]
        }
        with redirect_stdout(StringIO()):
            await session2.process_message("first")
            self.assertIn("temp fail", session2.last_error)
            await session2.process_message("second")
        self.assertIsNone(session2.last_error)
        self.assertEqual(session2.last_response, "recovered ok")
