"""将核心编排层的 UI 调用适配为结构化事件流与异步交互 Future 桥。"""

import asyncio
import time
import uuid
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Deque, Optional

from ..todo import TaskStatus, TodoList
from ..ui import build_tool_preview

_DISCONNECTED = object()
_TOOL_ARGS_EMIT_STEP = 256
_TOOL_ARGS_EMIT_INTERVAL = 0.08
_ALLOWED_LOOP_ACTIONS = frozenset({"continue", "finish", "abort", "guide"})
_ALLOWED_PLAN_ACTIONS = frozenset({"execute", "revise", "cancel"})
_ALLOWED_LOG_LEVELS = frozenset({"debug", "info", "warn", "error"})
_ALLOWED_LOG_CATEGORIES = frozenset({"routing", "llm", "leader", "worker", "tool", "system"})
_MAX_LOG_DETAIL_CHARS = 4000
_TOOL_LOG_ARGS = {
    "read_file": ("offset", "limit"),
    "search_code": ("offset", "max_matches"),
    "check_command": ("job_id", "since", "wait_seconds", "tail_lines"),
}


def _infer_monitor_log_level(message: str) -> str:
    text = str(message or "")
    if any(k in text for k in ("失败", "异常", "出错", "错误", "中断")):
        return "error"
    if any(k in text for k in ("预警", "降级", "重试", "串行", "超时", "上限", "停滞", "循环", "中止")):
        return "warn"
    return "info"


def _default_assumption_reply(default_assumption: str) -> str:
    clean = (default_assumption or "").strip()
    if clean:
        return f"（未收到用户输入，采用默认方案：{clean}）"
    return "（未收到用户输入，请采用最合理的默认方案继续）"


def _parse_action_reply(
    value: Any,
    allowed: frozenset[str],
    fallback: str,
) -> tuple[str, str]:
    if isinstance(value, tuple) and len(value) == 2:
        action, text = value[0], value[1]
    elif isinstance(value, dict):
        action, text = value.get("action"), value.get("text", "")
    elif isinstance(value, str):
        action, text = value, ""
    else:
        return fallback, ""
    action_str = str(action or "").strip().lower()
    if action_str not in allowed:
        return fallback, ""
    return action_str, str(text or "").strip()


class _WebLiveSession:
    """将单模型流式思考、正文与工具参数进度转为节流事件。"""

    def __init__(self, adapter: "WebUIAdapter", enabled: bool = True):
        self._adapter = adapter
        self.enabled = enabled
        self.thinking_total_chars = 0
        self.content_total_chars = 0
        self.tool_name: Optional[str] = None
        self.tool_args_chars = 0
        self._last_emitted_args_chars = 0
        self._last_emitted_args_time = 0.0

    def __enter__(self) -> "_WebLiveSession":
        if self.enabled:
            self._adapter.emit({"type": "stream_start"})
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.enabled:
            self._adapter.emit({
                "type": "stream_end",
                "thinking_chars": self.thinking_total_chars,
                "content_chars": self.content_total_chars,
                "tool_name": self.tool_name,
                "tool_args_chars": self.tool_args_chars,
            })

    def update_thinking(self, chunk: str) -> None:
        if not chunk:
            return
        self.thinking_total_chars += len(chunk)
        if self.enabled:
            self._adapter.emit({
                "type": "thinking_delta",
                "delta": chunk,
                "total_chars": self.thinking_total_chars,
            })

    def update_content(self, chunk: str) -> None:
        if not chunk:
            return
        self.content_total_chars += len(chunk)
        if self.enabled:
            self._adapter.emit({
                "type": "content_delta",
                "delta": chunk,
                "total_chars": self.content_total_chars,
            })

    def update_tool(self, tool_name: str, args_chunk: str) -> None:
        changed_tool = tool_name != self.tool_name
        if changed_tool:
            self.tool_name = tool_name
            self._last_emitted_args_chars = 0
        if args_chunk:
            self.tool_args_chars += len(args_chunk)
        if not self.enabled:
            return
        now = time.monotonic()
        elapsed_enough = (
            self.tool_args_chars > self._last_emitted_args_chars
            and (now - self._last_emitted_args_time) >= _TOOL_ARGS_EMIT_INTERVAL
        )
        if (
            changed_tool
            or (self.tool_args_chars - self._last_emitted_args_chars >= _TOOL_ARGS_EMIT_STEP)
            or elapsed_enough
        ):
            self._last_emitted_args_chars = self.tool_args_chars
            self._last_emitted_args_time = now
            self._adapter.emit({
                "type": "tool_preparing",
                "tool_name": tool_name,
                "args_chars": self.tool_args_chars,
            })


class _WebLeaderMonitor:
    """镜像 LeaderMonitor 接口，并将状态变化实时推送给 Web 前端。"""

    def __init__(
        self,
        adapter: "WebUIAdapter",
        leader_role: str = "Leader",
        max_rounds: Optional[int] = None,
    ):
        self._adapter = adapter
        self.logs: Deque[str] = deque(maxlen=20)
        self.tasks: dict[str, dict[str, str]] = {}
        self.current_round = 0
        self.max_rounds = max_rounds
        self.leader_role = leader_role
        self.phase = "初始化中"
        self.start_time = time.time()
        self.active: bool = True

    def snapshot(self) -> dict[str, Any]:
        elapsed = int(time.time() - self.start_time) if self.start_time else 0
        return {
            "kind": "leader",
            "leader_role": self.leader_role,
            "current_round": self.current_round,
            "max_rounds": self.max_rounds,
            "phase": self.phase,
            "elapsed": max(0, elapsed),
            "active": self.active,
            "tasks": [{"id": task_id, **info} for task_id, info in self.tasks.items()],
            "logs": list(self.logs),
        }

    def _push(self) -> None:
        self._adapter.emit({"type": "monitor_update", "monitor": self.snapshot()})

    def add_log(self, message: str) -> None:
        text = str(message).strip()
        self.logs.append(text)
        self._push()
        self._adapter.emit_log(
            text,
            level=_infer_monitor_log_level(text),
            category="leader",
            role=self.leader_role,
        )

    def update_round(self, current: int, max_rounds: Optional[int] = None) -> None:
        self.current_round = current
        self.max_rounds = max_rounds
        self._push()

    def set_phase(self, phase: str) -> None:
        self.phase = str(phase).strip()
        self._push()

    def add_task(
        self,
        task_id: str,
        desc: str,
        worker: str,
        status: str = "pending",
        detail: str = "",
    ) -> None:
        self.tasks[task_id] = {
            "desc": str(desc),
            "worker": str(worker),
            "status": str(status),
            "detail": str(detail or ""),
        }
        self._push()

    def update_task(self, task_id: str, status: str, detail: Optional[str] = None) -> None:
        if task_id not in self.tasks:
            return
        self.tasks[task_id]["status"] = str(status)
        if detail is not None:
            self.tasks[task_id]["detail"] = str(detail)
        self._push()

    def finalize_abnormal(self, *, cancelled: bool = False, reason: str = "") -> None:
        detail = "已取消" if cancelled else "异常中断"
        for info in self.tasks.values():
            if info["status"] in ("running", "pending", "assigned"):
                info["status"] = "failed"
                info["detail"] = detail
        self.phase = "已取消" if cancelled else (str(reason).strip() or "执行异常")


class _WebParallelMonitor:
    """镜像 ParallelMonitor 接口，仅上报模块状态与日志。"""

    def __init__(self, adapter: "WebUIAdapter", title: str = "并行执行"):
        self._adapter = adapter
        self.logs: Deque[str] = deque(maxlen=20)
        self.tasks: dict[str, str] = {}
        self.title = title
        self.start_time: float = time.time()
        self.active: bool = True

    def snapshot(self) -> dict[str, Any]:
        elapsed = int(time.time() - self.start_time) if self.start_time else 0
        return {
            "kind": "parallel",
            "title": self.title,
            "elapsed": max(0, elapsed),
            "active": self.active,
            "tasks": [{"name": name, "status": status} for name, status in self.tasks.items()],
            "logs": list(self.logs),
        }

    def _push(self) -> None:
        self._adapter.emit({"type": "monitor_update", "monitor": self.snapshot()})

    def add_log(self, message: str) -> None:
        text = str(message).strip()
        self.logs.append(text)
        self._push()
        self._adapter.emit_log(
            text,
            level=_infer_monitor_log_level(text),
            category="worker",
        )

    def update_task(self, name: str, status: str) -> None:
        self.tasks[str(name)] = str(status)
        self._push()

    def finalize_abnormal(self, *, cancelled: bool = False, reason: str = "") -> None:
        final_status = "已取消" if cancelled else "失败：执行中断"
        for name, status in list(self.tasks.items()):
            if not any(k in status for k in ("已完成", "Completed", "Done", "失败", "Failed", "已取消")):
                self.tasks[name] = final_status


class WebUIAdapter:
    """Web 工作台 UI 适配器：输出写入事件队列，阻塞交互通过 Future 挂起等待前端回传。"""

    def __init__(
        self,
        queue: Optional[asyncio.Queue[dict[str, Any]]] = None,
        *,
        on_tool_result: Optional[Callable[[], None]] = None,
        on_log: Optional[Callable[[dict[str, Any]], None]] = None,
    ):
        self.queue: asyncio.Queue[dict[str, Any]] = queue if queue is not None else asyncio.Queue()
        self._on_tool_result = on_tool_result
        self._on_log = on_log
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._closed = False
        self._active_monitor: Any = None

    def emit_log(
        self,
        message: str,
        *,
        level: str = "info",
        category: str = "system",
        role: str = "",
        task_id: str = "",
        detail: str = "",
    ) -> None:
        norm_level = str(level or "info").strip().lower()
        if norm_level not in _ALLOWED_LOG_LEVELS:
            norm_level = "info"
        norm_cat = str(category or "system").strip().lower()
        if norm_cat not in _ALLOWED_LOG_CATEGORIES:
            norm_cat = "system"
        clean_detail = str(detail or "")
        if len(clean_detail) > _MAX_LOG_DETAIL_CHARS:
            clean_detail = clean_detail[:_MAX_LOG_DETAIL_CHARS] + "\n...[日志详情已截断]"
        entry: dict[str, Any] = {
            "ts": time.time(),
            "level": norm_level,
            "category": norm_cat,
            "role": str(role or ""),
            "task_id": str(task_id or ""),
            "message": str(message or "").strip(),
            "detail": clean_detail,
        }
        if self._on_log is not None:
            try:
                self._on_log(entry)
                return
            except Exception:
                pass
        self.emit({"type": "log_entry", "entry": entry})

    @property
    def is_monitor_active(self) -> bool:
        return self._active_monitor is not None

    def emit(self, event: dict[str, Any]) -> None:
        if self._closed:
            return
        self.queue.put_nowait(event)

    def _create_pending(self, event: dict[str, Any]) -> tuple[str, asyncio.Future[Any]]:
        request_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[request_id] = future
        self.emit({**event, "request_id": request_id})
        return request_id, future

    def resolve_interaction(self, request_id: str, value: Any) -> bool:
        future = self._pending.pop(request_id, None)
        if future is None or future.done():
            return False
        future.set_result(value)
        return True

    def cancel_pending(self) -> None:
        """唤醒并释放当前挂起的交互 Future，但保持事件队列可用。"""
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_result(_DISCONNECTED)

    def close(self) -> None:
        self._closed = True
        self.cancel_pending()

    def log_monitor(self, message: str) -> None:
        if self._active_monitor is not None and hasattr(self._active_monitor, "add_log"):
            self._active_monitor.add_log(message)

    def print_todo_list(self, todo_list: TodoList) -> None:
        total = len(todo_list.items)
        completed = sum(1 for item in todo_list.items if item.status == TaskStatus.COMPLETED)
        if self.is_monitor_active:
            self.log_monitor(f"更新任务清单 ({completed}/{total})")
        self.emit({
            "type": "todo_update",
            "title": todo_list.title,
            "completed": completed,
            "total": total,
            "items": [
                {"id": item.id, "content": item.content, "status": item.status.value}
                for item in todo_list.items
            ],
        })

    def create_live_session(self) -> _WebLiveSession:
        return _WebLiveSession(self, enabled=self._active_monitor is None)

    def create_parallel_monitor(self, title: str = "并行执行") -> _WebParallelMonitor:
        return _WebParallelMonitor(self, title=title)

    def create_leader_monitor(
        self,
        leader_role: str = "Leader",
        max_rounds: Optional[int] = None,
    ) -> _WebLeaderMonitor:
        return _WebLeaderMonitor(self, leader_role=leader_role, max_rounds=max_rounds)

    @contextmanager
    def live_monitor(self, monitor: Any, refresh_per_second: int = 4):
        self._active_monitor = monitor
        if hasattr(monitor, "active"):
            monitor.active = True
        snapshot = monitor.snapshot() if hasattr(monitor, "snapshot") else {}
        self.emit({"type": "monitor_start", "monitor": snapshot})
        try:
            yield
        except asyncio.CancelledError:
            if hasattr(monitor, "finalize_abnormal"):
                monitor.finalize_abnormal(cancelled=True)
            raise
        except BaseException as exc:
            if hasattr(monitor, "finalize_abnormal"):
                monitor.finalize_abnormal(cancelled=False, reason=f"执行异常：{exc}")
            raise
        finally:
            if hasattr(monitor, "active"):
                monitor.active = False
            end_snapshot = monitor.snapshot() if hasattr(monitor, "snapshot") else {}
            self._active_monitor = None
            self.emit({"type": "monitor_end", "monitor": end_snapshot})

    def print_banner(self) -> None:
        return

    def print_welcome(
        self,
        working_dir: str | Path,
        mode_label: str,
        roles: list[str],
        instruction_files: Optional[list[str]] = None,
    ) -> None:
        self.emit({
            "type": "welcome",
            "working_dir": str(working_dir),
            "mode_label": mode_label,
            "roles": list(roles),
            "instruction_files": list(instruction_files or []),
        })

    def print_goodbye(self) -> None:
        self.emit({"type": "goodbye"})

    def print_turn_header(self, title: str) -> None:
        self.emit({"type": "turn_header", "title": str(title)})
        self.emit_log(f"开始回合：{title}", category="system")

    def print_turn_footer(self, elapsed: float, stats_obj: Any = None, extra: str = "") -> None:
        stats_payload: Optional[dict[str, Any]] = None
        if stats_obj is not None and getattr(stats_obj, "total_calls", 0) > 0:
            stats_payload = {
                "total_calls": int(getattr(stats_obj, "total_calls", 0)),
                "total_prompt_tokens": int(getattr(stats_obj, "total_prompt_tokens", 0)),
                "total_completion_tokens": int(getattr(stats_obj, "total_completion_tokens", 0)),
                "total_cached_tokens": int(getattr(stats_obj, "total_cached_tokens", 0)),
                "total_tokens_estimate": int(getattr(stats_obj, "total_tokens_estimate", 0)),
                "tokens_summary": (
                    stats_obj.format_total_tokens() if hasattr(stats_obj, "format_total_tokens") else ""
                ),
                "cost": stats_obj.format_cost() if hasattr(stats_obj, "format_cost") else "",
            }
        self.emit({
            "type": "turn_footer",
            "elapsed": round(float(elapsed), 3),
            "extra": extra,
            "stats": stats_payload,
        })

    def print_thinking(self, thought: str) -> None:
        self.emit({"type": "thinking", "text": str(thought)})

    def clear_thinking(self) -> None:
        self.emit({"type": "clear_thinking"})

    def print_tool_start(
        self,
        tool_name: str,
        args: dict,
        role: str = "",
        *,
        call_id: str = "",
    ) -> None:
        prefix = f"[{role}] " if role else ""
        target = next(
            (args[key] for key in (
                "command", "file_path", "path", "directory_path", "source", "pattern", "url"
            ) if key in args),
            "",
        )
        target_str = str(target)
        params = ", ".join(
            f"{key}={args[key]}" for key in _TOOL_LOG_ARGS.get(tool_name, ())
            if args.get(key) is not None
        )
        suffix = f" ({params})" if params and target_str else params
        log_target = target_str + suffix
        # 路径很长时先缩短路径，仍在日志列表中显示翻页位置。
        preview = log_target[:160]
        if len(log_target) > 160 and suffix and len(suffix) < 157:
            preview = target_str[:157 - len(suffix)] + "..." + suffix
        # 监控面板活跃时主时间线隐去参数，但专属日志看板仍保留目标路径/命令便于排障
        self.emit_log(
            f"调用工具 {tool_name}" + (f"：{preview}" if preview else ""),
            category="tool",
            role=role,
            detail=log_target if len(log_target) > 160 else "",
        )
        if self.is_monitor_active:
            self.log_monitor(f"{prefix}执行 {tool_name}")
            self.emit({
                "type": "tool_start",
                "call_id": str(call_id or ""),
                "role": role,
                "tool_name": tool_name,
                "target": "",
            })
            return
        self.emit({
            "type": "tool_start",
            "call_id": str(call_id or ""),
            "role": role,
            "tool_name": tool_name,
            "target": target_str,
        })

    def _notify_tool_result(self) -> None:
        if self._on_tool_result is None:
            return
        try:
            self._on_tool_result()
        except Exception:
            pass

    def print_tool_result(
        self,
        tool_name: str,
        success: bool,
        output: str = "",
        role: str = "",
        *,
        call_id: str = "",
    ) -> None:
        prefix = f"[{role}] " if role else ""
        summary = ""
        if not success and output:
            summary = next((line.strip() for line in output.splitlines() if line.strip()), "")
        self.emit_log(
            f"工具 {tool_name} {'完成' if success else '失败'}" + (f"：{summary[:160]}" if (not success and summary) else ""),
            level="info" if success else "error",
            category="tool",
            role=role,
            detail=(output or "")[:_MAX_LOG_DETAIL_CHARS] if not success else "",
        )
        if self.is_monitor_active:
            icon = "✓" if success else "✗"
            self.log_monitor(f"{prefix}{icon} {tool_name}")
            self.emit({
                "type": "tool_result",
                "call_id": str(call_id or ""),
                "role": role,
                "tool_name": tool_name,
                "success": bool(success),
                "summary": "",
            })
            self._notify_tool_result()
            return
        self.emit({
            "type": "tool_result",
            "call_id": str(call_id or ""),
            "role": role,
            "tool_name": tool_name,
            "success": bool(success),
            "summary": summary[:300],
        })
        self._notify_tool_result()

    def print_phase(self, phase: str, description: str = "") -> None:
        self.emit({"type": "phase", "phase": str(phase), "description": str(description)})
        msg = f"{phase}" + (f"：{description}" if description else "")
        self.emit_log(msg, category="system")

    def print_module_status(self, modules: list[dict]) -> None:
        self.emit({"type": "module_status", "modules": list(modules)})

    def print_error(self, error: str) -> None:
        self.emit({"type": "error", "message": str(error)})
        self.emit_log(str(error), level="error", category="system", detail=str(error))

    def print_stats(self, stats_data: dict) -> None:
        self.emit({"type": "stats", "data": dict(stats_data)})

    async def confirm_tool(
        self,
        role: str,
        name: str,
        args: dict,
        working_dir: str,
    ) -> bool | str:
        if self._closed:
            return False
        from ..tools.base import assess_tool_risk, get_session_allow_scope

        risk_level, risk_reason = assess_tool_risk(name, args, working_dir)
        _, scope_label = get_session_allow_scope(name, args)
        detail_lines, preview_lines = await asyncio.to_thread(
            build_tool_preview, name, args, working_dir
        )
        if self._closed:
            return False
        request_id, future = self._create_pending({
            "type": "approval_request",
            "role": role,
            "tool_name": name,
            "args": args,
            "working_dir": working_dir,
            "risk_level": risk_level,
            "risk_reason": risk_reason,
            "scope_label": scope_label,
            "allow_session": risk_level != "high",
            "details": detail_lines,
            "preview": [{"text": text, "style": style} for text, style in preview_lines],
        })
        try:
            raw = await future
        finally:
            self._pending.pop(request_id, None)
        if raw is _DISCONNECTED:
            return False
        # 服务端再次拦住伪造的 session 授权请求，避免高危操作绕过确认
        if risk_level == "high":
            return True if (raw is True or raw == "once") else False
        if raw == "session":
            return "session"
        if raw is True or raw == "once":
            return "once"
        return False

    async def ask_user(
        self,
        role: str,
        question: str,
        options: Optional[list[str]] = None,
        default_assumption: str = "",
    ) -> str:
        if self._closed:
            return _default_assumption_reply(default_assumption)
        clean_options = [str(opt).strip() for opt in (options or []) if str(opt).strip()]
        request_id, future = self._create_pending({
            "type": "ask_user_request",
            "role": role,
            "question": question,
            "options": clean_options,
            "default_assumption": default_assumption,
        })
        try:
            raw = await future
        finally:
            self._pending.pop(request_id, None)
        if raw is _DISCONNECTED:
            return _default_assumption_reply(default_assumption)
        text = str(raw or "").strip()
        if not text:
            if default_assumption and default_assumption.strip():
                return f"（用户采用默认方案：{default_assumption.strip()}）"
            if clean_options:
                return clean_options[0]
            return "（用户未补充，请采用最合理的默认方案继续）"
        return text

    async def prompt_loop_intervention(
        self,
        role: str,
        step: int,
        reason: str,
        stats_summary: str = "",
    ) -> tuple[str, str]:
        if self._closed:
            return "abort", ""
        request_id, future = self._create_pending({
            "type": "loop_intervention_request",
            "role": role,
            "step": step,
            "reason": reason,
            "stats_summary": stats_summary,
        })
        try:
            raw = await future
        finally:
            self._pending.pop(request_id, None)
        if raw is _DISCONNECTED:
            return "abort", ""
        return _parse_action_reply(raw, _ALLOWED_LOOP_ACTIONS, "abort")

    async def confirm_plan_execution(self, plan_text: str) -> tuple[str, str]:
        if self._closed:
            return "cancel", ""
        request_id, future = self._create_pending({
            "type": "plan_confirm_request",
            "plan_text": plan_text,
        })
        try:
            raw = await future
        finally:
            self._pending.pop(request_id, None)
        if raw is _DISCONNECTED:
            return "cancel", ""
        return _parse_action_reply(raw, _ALLOWED_PLAN_ACTIONS, "cancel")
