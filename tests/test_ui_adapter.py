import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hydra_code.clients.base import ToolCall
from hydra_code.todo import TaskStatus, TodoList
from hydra_code.tools.base import ToolRegistry
from hydra_code.tools.file_tools import WriteFileTool
from hydra_code.tools.todo_tools import TodoWriteTool
from hydra_code.ui import HydraUI, console, ui, use_ui
from hydra_code.web import WebUIAdapter


def _drain(queue: asyncio.Queue) -> list[dict]:
    events: list[dict] = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


class UIAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_contextvar_isolates_concurrent_sessions_and_suppresses_console(self):
        self.assertIsInstance(ui, HydraUI)
        adapter_a = WebUIAdapter()
        adapter_b = WebUIAdapter()

        async def worker(adapter: WebUIAdapter, label: str):
            with use_ui(adapter, suppress_console=True):
                ui.print_phase(label)
                console.print("SHOULD_BE_SUPPRESSED")
                await asyncio.sleep(0.01)
                ui.print_thinking(f"thought-{label}")

        with patch.object(console.__class__.__bases__[0], "print") as mock_console_print:
            await asyncio.gather(worker(adapter_a, "A"), worker(adapter_b, "B"))
            mock_console_print.assert_not_called()

        events_a = _drain(adapter_a.queue)
        events_b = _drain(adapter_b.queue)
        core_a = [e for e in events_a if e["type"] != "log_entry"]
        core_b = [e for e in events_b if e["type"] != "log_entry"]
        self.assertEqual([e["type"] for e in core_a], ["phase", "thinking"])
        self.assertEqual(core_a[0]["phase"], "A")
        self.assertEqual(core_a[1]["text"], "thought-A")
        self.assertEqual([e["type"] for e in core_b], ["phase", "thinking"])
        self.assertEqual(core_b[0]["phase"], "B")
        self.assertEqual(core_b[1]["text"], "thought-B")
        self.assertEqual([e["entry"]["message"] for e in events_a if e["type"] == "log_entry"], ["A"])
        self.assertEqual([e["entry"]["message"] for e in events_b if e["type"] == "log_entry"], ["B"])

        # 退出 use_ui 后应恢复默认终端 UI
        with patch.object(ui, "print_phase") as mock_default:
            ui.print_phase("RESTORED")
            mock_default.assert_called_once_with("RESTORED")

    async def test_streaming_monitors_and_todo_emit_structured_events(self):
        adapter = WebUIAdapter()
        with use_ui(adapter):
            with ui.create_live_session() as live:
                live.update_thinking("思考")
                live.update_content("正文")
                live.update_tool("write_file", "a" * 300)
                live.update_tool("write_file", "b" * 10)
                live.update_tool("write_file", "c" * 300)

            leader_mon = ui.create_leader_monitor("opus", max_rounds=10)
            with ui.live_monitor(leader_mon):
                leader_mon.update_round(1, 10)
                leader_mon.add_task("t1", "写代码", "sonnet", "running")
                leader_mon.update_task("t1", "completed", detail="通过")
                ui.print_tool_start("write_file", {"file_path": "secret.py"}, role="sonnet", call_id="tc-mon-1")
                ui.print_tool_result("write_file", True, "", role="sonnet", call_id="tc-mon-1")
                todo_tool = TodoWriteTool(TodoList(title="步骤"))
                await todo_tool.execute(
                    {"items": [{"content": "完成适配", "status": "completed"}]},
                    ".",
                )

            ui.print_tool_start("read_file", {"file_path": "a.py"}, role="fast", call_id="tc-norm-1")
            ui.print_tool_result("read_file", True, "ok", role="fast", call_id="tc-norm-1")

            parallel_mon = ui.create_parallel_monitor("并发批次")
            with ui.live_monitor(parallel_mon):
                parallel_mon.update_task("mod_a", "执行中")
                parallel_mon.add_log("mod_a 启动")

        events = _drain(adapter.queue)
        types = [e["type"] for e in events]
        self.assertIn("stream_start", types)
        self.assertIn("thinking_delta", types)
        self.assertIn("content_delta", types)
        self.assertIn("stream_end", types)
        tool_preps = [e for e in events if e["type"] == "tool_preparing"]
        self.assertEqual(len(tool_preps), 2)
        self.assertEqual(tool_preps[0]["args_chars"], 300)
        self.assertEqual(tool_preps[1]["args_chars"], 610)

        monitor_tool_start = next(e for e in events if e["type"] == "tool_start" and e["call_id"] == "tc-mon-1")
        self.assertEqual(monitor_tool_start["target"], "")
        monitor_tool_end = next(e for e in events if e["type"] == "tool_result" and e["call_id"] == "tc-mon-1")
        self.assertTrue(monitor_tool_end["success"])
        norm_tool_start = next(e for e in events if e["type"] == "tool_start" and e["call_id"] == "tc-norm-1")
        self.assertEqual(norm_tool_start["target"], "a.py")
        norm_tool_end = next(e for e in events if e["type"] == "tool_result" and e["call_id"] == "tc-norm-1")
        self.assertTrue(norm_tool_end["success"])

        todo_event = next(e for e in events if e["type"] == "todo_update")
        self.assertEqual(todo_event["completed"], 1)
        self.assertEqual(todo_event["total"], 1)
        self.assertEqual(todo_event["items"][0]["status"], TaskStatus.COMPLETED.value)

        leader_updates = [e for e in events if e["type"] == "monitor_update" and e["monitor"]["kind"] == "leader"]
        self.assertTrue(any(u["monitor"]["tasks"] and u["monitor"]["tasks"][0]["status"] == "completed" for u in leader_updates))
        self.assertTrue(all(u["monitor"]["active"] is True and u["monitor"]["elapsed"] >= 0 for u in leader_updates))
        leader_start = next(e for e in events if e["type"] == "monitor_start" and e["monitor"]["kind"] == "leader")
        leader_end = next(e for e in events if e["type"] == "monitor_end" and e["monitor"]["kind"] == "leader")
        self.assertIs(leader_start["monitor"]["active"], True)
        self.assertIs(leader_end["monitor"]["active"], False)
        self.assertGreaterEqual(leader_end["monitor"]["elapsed"], 0)
        parallel_updates = [e for e in events if e["type"] == "monitor_update" and e["monitor"]["kind"] == "parallel"]
        self.assertTrue(any(u["monitor"]["title"] == "并发批次" for u in parallel_updates))
        parallel_end = next(e for e in events if e["type"] == "monitor_end" and e["monitor"]["kind"] == "parallel")
        self.assertIs(parallel_end["monitor"]["active"], False)
        self.assertGreaterEqual(parallel_end["monitor"]["elapsed"], 0)

    async def test_interaction_bridges_and_high_risk_rejects_forged_session(self):
        adapter = WebUIAdapter()

        # 高危工具拒绝伪造的 "session" 授权
        task_high = asyncio.create_task(
            adapter.confirm_tool("opus", "delete_file", {"file_path": "a.txt"}, ".")
        )
        req_high = await adapter.queue.get()
        self.assertEqual(req_high["type"], "approval_request")
        self.assertEqual(req_high["risk_level"], "high")
        self.assertFalse(req_high["allow_session"])
        self.assertTrue(adapter.resolve_interaction(req_high["request_id"], "session"))
        self.assertIs(await task_high, False)

        # 高危工具接受单次确认
        task_high_once = asyncio.create_task(
            adapter.confirm_tool("opus", "delete_file", {"file_path": "a.txt"}, ".")
        )
        req_high_once = await adapter.queue.get()
        adapter.resolve_interaction(req_high_once["request_id"], "once")
        self.assertIs(await task_high_once, True)

        # ask_user
        task_ask = asyncio.create_task(
            adapter.ask_user("opus", "选哪个方案？", options=["A", "B"], default_assumption="A")
        )
        req_ask = await adapter.queue.get()
        self.assertEqual(req_ask["type"], "ask_user_request")
        adapter.resolve_interaction(req_ask["request_id"], "")
        self.assertIn("A", await task_ask)

        # loop intervention
        task_loop = asyncio.create_task(
            adapter.prompt_loop_intervention("sonnet", 8, "重复失败", "calls=8")
        )
        req_loop = await adapter.queue.get()
        self.assertEqual(req_loop["type"], "loop_intervention_request")
        adapter.resolve_interaction(req_loop["request_id"], {"action": "guide", "text": "换个思路"})
        self.assertEqual(await task_loop, ("guide", "换个思路"))

        # plan confirmation
        task_plan = asyncio.create_task(adapter.confirm_plan_execution("方案正文"))
        req_plan = await adapter.queue.get()
        self.assertEqual(req_plan["type"], "plan_confirm_request")
        adapter.resolve_interaction(req_plan["request_id"], {"action": "revise", "text": "拆分任务"})
        self.assertEqual(await task_plan, ("revise", "拆分任务"))

        # 关闭连接后挂起的交互应安全退出且默认拒绝/中止/取消
        t1 = asyncio.create_task(adapter.confirm_tool("fast", "write_file", {"file_path": "x.py", "content": "1"}, "."))
        t2 = asyncio.create_task(adapter.ask_user("fast", "继续？", default_assumption="保持现状"))
        t3 = asyncio.create_task(adapter.prompt_loop_intervention("fast", 5, "停滞"))
        t4 = asyncio.create_task(adapter.confirm_plan_execution("计划"))
        await asyncio.sleep(0)
        adapter.close()
        self.assertIs(await t1, False)
        self.assertIn("保持现状", await t2)
        self.assertEqual(await t3, ("abort", ""))
        self.assertEqual(await t4, ("cancel", ""))

    async def test_tool_registry_write_file_approval_via_web_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "hello.txt"
            target.write_text("old line\n", encoding="utf-8")
            registry = ToolRegistry(auto_approve=False, interactive=True)
            registry.register(WriteFileTool())
            registry.mark_file_read("hello.txt", tmp)
            adapter = WebUIAdapter()

            async def approve_once():
                req = await adapter.queue.get()
                while req["type"] != "approval_request":
                    req = await adapter.queue.get()
                self.assertEqual(req["tool_name"], "write_file")
                self.assertTrue(req["allow_session"])
                self.assertTrue(any("-old line" in item["text"] for item in req["preview"]))
                self.assertTrue(any("+new line" in item["text"] for item in req["preview"]))
                adapter.resolve_interaction(req["request_id"], "once")

            approver = asyncio.create_task(approve_once())
            with use_ui(adapter):
                call = ToolCall(
                    id="c1",
                    name="write_file",
                    arguments={"file_path": "hello.txt", "content": "new line\n"},
                )
                result = await registry.execute(call, tmp, role="sonnet")
            await approver
            self.assertTrue(result.success)
            self.assertEqual(target.read_text(encoding="utf-8"), "new line\n")

    async def test_live_monitor_finalizes_abnormal_and_cancelled_states(self):
        adapter = WebUIAdapter()

        leader_mon = adapter.create_leader_monitor("opus", 5)
        leader_mon.add_task("t1", "探索目录", "pro", "running", detail="思考中")
        leader_mon.add_task("t2", "已完成任务", "fast", "completed")
        leader_mon.set_phase("第 1 轮：Leader 思考中...")
        with self.assertRaises(asyncio.CancelledError):
            with adapter.live_monitor(leader_mon):
                raise asyncio.CancelledError()

        events = []
        while not adapter.queue.empty():
            events.append(adapter.queue.get_nowait())
        end_ev = next(e for e in reversed(events) if e["type"] == "monitor_end")
        self.assertFalse(end_ev["monitor"]["active"])
        self.assertEqual(end_ev["monitor"]["phase"], "已取消")
        tasks_by_id = {t["id"]: t for t in end_ev["monitor"]["tasks"]}
        self.assertEqual(tasks_by_id["t1"]["status"], "failed")
        self.assertEqual(tasks_by_id["t1"]["detail"], "已取消")
        self.assertEqual(tasks_by_id["t2"]["status"], "completed")

        parallel_mon = adapter.create_parallel_monitor("并行执行")
        parallel_mon.update_task("m1", "步骤 2/15")
        parallel_mon.update_task("m2", "已完成")
        with self.assertRaises(RuntimeError):
            with adapter.live_monitor(parallel_mon):
                raise RuntimeError("boom")

        events.clear()
        while not adapter.queue.empty():
            events.append(adapter.queue.get_nowait())
        p_end_ev = next(e for e in reversed(events) if e["type"] == "monitor_end")
        p_tasks = {t["name"]: t["status"] for t in p_end_ev["monitor"]["tasks"]}
        self.assertEqual(p_tasks["m1"], "失败：执行中断")
        self.assertEqual(p_tasks["m2"], "已完成")

    async def test_read_file_log_includes_range_and_loop_monitor_log_is_warn(self):
        adapter = WebUIAdapter()
        with use_ui(adapter):
            ui.print_tool_start(
                "read_file",
                {"file_path": "js/ai.js", "offset": 180, "limit": 200},
                role="opus",
                call_id="rf-1",
            )
            mon = ui.create_leader_monitor("opus", None)
            with ui.live_monitor(mon):
                mon.add_log("task_1（fast）循环停滞：重复执行了 4 步循环")

        events = _drain(adapter.queue)
        tool_start = next(e for e in events if e["type"] == "tool_start" and e["call_id"] == "rf-1")
        self.assertEqual(tool_start["target"], "js/ai.js")
        log_entries = [e["entry"] for e in events if e["type"] == "log_entry"]
        read_log = next(entry for entry in log_entries if entry["category"] == "tool")
        self.assertIn("js/ai.js (offset=180, limit=200)", read_log["message"])
        loop_log = next(entry for entry in log_entries if "循环停滞" in entry["message"])
        self.assertEqual(loop_log["level"], "warn")

    async def test_search_and_poll_logs_keep_ranges_and_ids_without_changing_target(self):
        adapter = WebUIAdapter()
        long_path = "subdir/" * 32
        adapter.print_tool_start("search_code", {
            "path": long_path, "offset": 0, "max_matches": 50, "pattern": "key",
        })
        adapter.print_tool_start("check_command", {"job_id": "job_1", "wait_seconds": 5, "since": 0})
        adapter.print_tool_start("check_command", {"job_id": "job_2", "tail_lines": 25})
        events = _drain(adapter.queue)
        logs = [event["entry"] for event in events if event["type"] == "log_entry"]
        targets = [event["target"] for event in events if event["type"] == "tool_start"]
        self.assertEqual(targets, [long_path, "", ""])
        self.assertIn("offset=0, max_matches=50", logs[0]["message"])
        self.assertIn(long_path, logs[0]["detail"])
        self.assertIn("job_id=job_1, since=0, wait_seconds=5", logs[1]["message"])
        self.assertIn("job_id=job_2, tail_lines=25", logs[2]["message"])
