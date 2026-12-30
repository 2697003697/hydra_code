"""
Hydra Code 终端 UI 组件。
统一视觉规范：主色 cyan、成功 green、警告/常规确认 yellow、错误/高危 red、辅助 dim；
使用自适应宽度的圆角 Panel 与 Rule，以及等宽友好的 Unicode 符号。
"""

import asyncio
import ctypes
import difflib
import os
import sys
import time
import unicodedata
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Deque, Optional

from rich.box import ROUNDED
from rich.cells import cell_len
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Confirm
from rich.rule import Rule
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from .todo import TaskStatus, TodoList

def _enable_windows_vt_mode() -> None:
    """在 Windows 控制台尝试开启虚拟终端（VT）序列，避免 Rich 退回慢速 legacy 模式。"""
    if sys.platform != "win32":
        return
    try:
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetConsoleMode.restype = wintypes.BOOL
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetConsoleMode.restype = wintypes.BOOL

        handle = kernel32.GetStdHandle(wintypes.DWORD(-11))  # STD_OUTPUT_HANDLE
        if not handle or handle == wintypes.HANDLE(-1).value:
            return
        mode = wintypes.DWORD()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            enable_vt = 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            if not (mode.value & enable_vt):
                kernel32.SetConsoleMode(handle, mode.value | enable_vt)
    except Exception:
        pass


def is_no_color_env() -> bool:
    """判断环境变量是否要求禁用终端颜色（遵循 NO_COLOR 规范）。"""
    return bool(os.environ.get("NO_COLOR", ""))


_CURRENT_UI: ContextVar[Optional[Any]] = ContextVar("hydra_current_ui", default=None)
_SUPPRESS_CONSOLE: ContextVar[bool] = ContextVar("hydra_suppress_console", default=False)


class _ContextConsole(Console):
    """支持按异步上下文静默终端输出，避免 Web 会话污染 CLI 控制台。"""

    def print(self, *objects: Any, **kwargs: Any) -> None:
        if _SUPPRESS_CONSOLE.get():
            return
        super().print(*objects, **kwargs)


if not is_no_color_env():
    _enable_windows_vt_mode()
console = _ContextConsole(no_color=is_no_color_env())


@contextmanager
def use_ui(backend: Any, *, suppress_console: bool = True):
    """在当前异步任务或线程上下文内临时切换 UI 后端，退出时自动恢复。"""
    ui_token = _CURRENT_UI.set(backend)
    console_token = _SUPPRESS_CONSOLE.set(suppress_console)
    try:
        yield backend
    finally:
        _SUPPRESS_CONSOLE.reset(console_token)
        _CURRENT_UI.reset(ui_token)


def configure_console(*, no_color: bool = False) -> None:
    """按 CLI 参数或 NO_COLOR 环境变量统一配置终端着色开关。"""
    disabled = bool(no_color) or is_no_color_env()
    console.no_color = disabled
    if disabled:
        console._color_system = None


_AMBIGUOUS_CHAR_MAP: dict[str, str] = {
    "\u201c": '"',   # “
    "\u201d": '"',   # ”
    "\u2018": "'",   # ‘
    "\u2019": "'",   # ’
    "\u2014": "--",  # —
    "\u2013": "-",   # –
    "\u2026": "...", # …
    "\u00b7": "|",   # ·
    "\u2022": "|",   # •
    "\u2192": "->",  # →
    "\u2190": "<-",  # ←
    "\u00d7": "x",   # ×
    "\u25c6": "*",   # ◆
    "\u25cf": "*",   # ●
    "\u25b6": ">",   # ▶
    "\u25cb": "-",   # ○
    "\u26a0": "[!]", # ⚠
}


def _visible(text: str) -> str:
    """将控制字符转义为可见字面量，防止终端指令注入。"""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def _sanitize_console_text(text: str) -> str:
    """将中文 Windows 终端下容易与 Rich 列宽计算冲突的歧义宽度（eaw=A）字符转为等宽 ASCII。"""
    out: list[str] = []
    for ch in text:
        mapped = _AMBIGUOUS_CHAR_MAP.get(ch)
        if mapped is not None:
            out.append(mapped)
        elif ord(ch) >= 128 and unicodedata.east_asian_width(ch) == "A":
            out.append("?")
        else:
            out.append(ch)
    return "".join(out)


def _fit_cells(text: str, max_cells: int) -> str:
    """按显示列宽安全截断单行文本，防止中文长行撑宽监控面板触发折行。"""
    if max_cells <= 4 or cell_len(text) <= max_cells:
        return text
    limit = max_cells - 3
    used = 0
    kept: list[str] = []
    for ch in text:
        w = cell_len(ch)
        if used + w > limit:
            break
        kept.append(ch)
        used += w
    return "".join(kept) + "..."


def _clip_line(text: str, max_chars: int = 100) -> str:
    """规范化为无歧义宽度字符的单行并截断，避免监控日志折行重影。"""
    single = _sanitize_console_text(_visible(str(text).replace("\r", " ").replace("\n", " ").strip()))
    if len(single) > max_chars:
        return single[:max_chars - 3] + "..."
    return single


def _build_diff_preview(before: str, after: str, max_lines: int = 24) -> list[tuple[str, str]]:
    """为工具确认面板生成带样式的统一 Diff 预览行。"""
    diff_lines = list(difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        fromfile="before",
        tofile="after",
        n=2,
        lineterm="",
    ))
    if not diff_lines:
        return [("（内容无变化）", "dim")]
    styled: list[tuple[str, str]] = []
    for line in diff_lines[:max_lines]:
        if line.startswith(("+++", "---")):
            style = "dim"
        elif line.startswith("+"):
            style = "green"
        elif line.startswith("-"):
            style = "red"
        elif line.startswith("@@"):
            style = "cyan"
        else:
            style = "dim"
        styled.append((_visible(line[:120]), style))
    if len(diff_lines) > max_lines:
        styled.append((f"... 其余 {len(diff_lines) - max_lines} 行已省略", "dim"))
    return styled


class TodoListRenderer:
    """渲染简洁的任务列表面板。"""

    def __init__(self, todo_list: TodoList):
        self.todo_list = todo_list

    def __rich__(self) -> RenderableType:
        table = Table(box=None, show_header=False, padding=(0, 1))
        table.add_column("状态", width=2)
        table.add_column("任务")

        for item in self.todo_list.items:
            status_icon = "-"
            style = "dim"
            if item.status == TaskStatus.IN_PROGRESS:
                status_icon = "*"
                style = "yellow"
            elif item.status == TaskStatus.COMPLETED:
                status_icon = "✓"
                style = "green"
            elif item.status == TaskStatus.FAILED:
                status_icon = "✗"
                style = "red"
            elif item.status == TaskStatus.SKIPPED:
                status_icon = "-"
                style = "dim"
            table.add_row(Text(status_icon, style=style), Text(_sanitize_console_text(_visible(item.content)), style=style))

        return Panel(
            table,
            title=Text(_sanitize_console_text(self.todo_list.title), style="bold cyan"),
            title_align="left",
            border_style="cyan",
            box=ROUNDED,
            padding=(0, 1),
        )


class ParallelMonitor:
    """渲染并行执行状态与滚动日志面板（仅展示状态，不回显 Worker 具体正文）。"""

    def __init__(self):
        self.logs: Deque[str] = deque(maxlen=4)
        self.tasks: dict[str, str] = {}
        self.spinner = Spinner("line", style="cyan")
        self.title = "并行执行"

    def add_log(self, message: str):
        self.logs.append(_clip_line(message))

    def update_task(self, name: str, status: str):
        self.tasks[name] = _clip_line(status, max_chars=48)

    def finalize_abnormal(self, *, cancelled: bool = False, reason: str = "") -> None:
        final_status = "已取消" if cancelled else "失败：执行中断"
        for name, status in list(self.tasks.items()):
            if not any(k in status for k in ("已完成", "Completed", "Done", "失败", "Failed", "已取消")):
                self.tasks[name] = final_status

    def __rich__(self) -> RenderableType:
        task_table = Table(box=None, show_header=True, header_style="dim", padding=(0, 1))
        task_table.add_column("", width=2, no_wrap=True)
        task_table.add_column("模块", ratio=2, no_wrap=True, overflow="crop")
        task_table.add_column("状态", ratio=2, no_wrap=True, overflow="crop")

        for name, status in self.tasks.items():
            if any(k in status for k in ("Completed", "Done", "已完成")):
                icon: RenderableType = Text("✓", style="green")
                status_style = "green"
            elif any(k in status for k in ("Failed", "失败")):
                icon = Text("✗", style="red")
                status_style = "red"
            elif "等待" in status:
                icon = Text("-", style="dim")
                status_style = "dim"
            else:
                icon = self.spinner
                status_style = "yellow"
            task_table.add_row(icon, Text(_clip_line(name, max_chars=48)), Text(_clip_line(status, max_chars=48), style=status_style))

        max_log_cells = max(24, console.width - 10)
        log_text = Text(style="dim")
        if self.logs:
            for idx, entry in enumerate(self.logs):
                if idx > 0:
                    log_text.append("\n")
                log_text.append(_fit_cells(f"- {entry}", max_log_cells))
        else:
            log_text.append("等待执行状态...")

        log_panel = Panel(
            log_text,
            title=Text("状态日志", style="cyan"),
            title_align="left",
            border_style="cyan dim",
            box=ROUNDED,
            padding=(0, 1),
        )

        return Group(
            Panel(
                task_table,
                title=Text(_sanitize_console_text(self.title), style="bold cyan"),
                title_align="left",
                border_style="cyan",
                box=ROUNDED,
                padding=(0, 1),
            ),
            log_panel,
        )


class LeaderMonitor:
    """渲染 Leader-Worker 执行状态、任务跟踪与活动日志面板。"""

    def __init__(self):
        self.logs: Deque[str] = deque(maxlen=5)
        self.tasks: dict[str, dict[str, str]] = {}  # task_id -> {desc, worker, status, detail}
        self.current_round: int = 0
        self.max_rounds: Optional[int] = None
        self.leader_role: str = "Leader"
        self.phase: str = "初始化中"
        self.spinner = Spinner("line", style="cyan")
        self.start_time: float = 0.0

    def add_log(self, message: str):
        self.logs.append(_clip_line(message))

    def update_round(self, current: int, max_rounds: Optional[int] = None):
        self.current_round = current
        self.max_rounds = max_rounds

    def set_phase(self, phase: str):
        self.phase = _clip_line(phase, max_chars=96)

    def add_task(
        self,
        task_id: str,
        desc: str,
        worker: str,
        status: str = "pending",
        detail: str = "",
    ):
        self.tasks[task_id] = {
            "desc": _clip_line(desc, max_chars=60),
            "worker": _clip_line(worker, max_chars=24),
            "status": status,
            "detail": _clip_line(detail, max_chars=32) if detail else "",
        }

    def update_task(self, task_id: str, status: str, detail: Optional[str] = None):
        if task_id in self.tasks:
            self.tasks[task_id]["status"] = status
            if detail is not None:
                self.tasks[task_id]["detail"] = _clip_line(detail, max_chars=32) if detail else ""

    def finalize_abnormal(self, *, cancelled: bool = False, reason: str = "") -> None:
        detail = "已取消" if cancelled else "异常中断"
        for info in self.tasks.values():
            if info["status"] in ("running", "pending", "assigned"):
                info["status"] = "failed"
                info["detail"] = detail
        self.phase = _clip_line("已取消" if cancelled else (reason or "执行异常"), max_chars=96)

    def __rich__(self) -> RenderableType:
        elapsed = int(time.time() - self.start_time) if self.start_time else 0
        elapsed_str = f"{elapsed // 60}分{elapsed % 60}秒" if elapsed >= 60 else f"{elapsed}秒"
        max_inner_cells = max(24, console.width - 8)

        if self.current_round > 0:
            if self.max_rounds and self.max_rounds > 0:
                progress = f"第 {self.current_round}/{self.max_rounds} 轮"
            else:
                progress = f"第 {self.current_round} 轮"
        else:
            progress = "启动中..."
        header_parts: list = [
            (_clip_line(self.leader_role, max_chars=24), "bold cyan"),
            (f"  |  {progress}  |  ", "dim"),
            (elapsed_str, "dim"),
        ]
        if self.phase:
            header_parts.extend([("\n", ""), (_fit_cells(_clip_line(self.phase, max_chars=96), max_inner_cells), "dim")])
        header = Text.assemble(*header_parts)

        task_table = Table(box=None, show_header=True, header_style="dim", padding=(0, 1))
        task_table.add_column("", width=2, no_wrap=True)
        task_table.add_column("任务", ratio=3, no_wrap=True, overflow="crop")
        task_table.add_column("执行者", ratio=1, no_wrap=True, overflow="crop")
        task_table.add_column("状态", ratio=2, no_wrap=True, overflow="crop")

        status_labels = {
            "pending": "等待中",
            "assigned": "已分配",
            "running": "执行中",
            "completed": "已完成",
            "reviewed": "已通过",
            "failed": "失败",
        }
        # 按任务插入顺序展示，避免 task_10 排在 task_2 之前
        for info in self.tasks.values():
            status = info["status"]
            if status in ("completed", "reviewed"):
                icon: RenderableType = Text("✓", style="green")
                status_style = "green"
            elif status == "failed":
                icon = Text("✗", style="red")
                status_style = "red"
            elif status == "running":
                icon = self.spinner
                status_style = "yellow"
            else:
                icon = Text("-", style="dim")
                status_style = "dim"

            label = status_labels.get(status, status)
            detail = info.get("detail", "")
            status_text = f"{label} - {detail}" if detail else label
            task_table.add_row(
                icon,
                Text(_clip_line(info["desc"], max_chars=60)),
                Text(_clip_line(info["worker"], max_chars=24), style="cyan"),
                Text(_clip_line(status_text, max_chars=48), style=status_style),
            )

        max_log_cells = max(24, console.width - 10)
        log_text = Text(style="dim")
        if self.logs:
            for idx, entry in enumerate(self.logs):
                if idx > 0:
                    log_text.append("\n")
                log_text.append(_fit_cells(f"- {entry}", max_log_cells))
        else:
            log_text.append("等待中...")

        log_panel = Panel(
            log_text,
            title=Text("活动日志", style="cyan"),
            title_align="left",
            border_style="cyan dim",
            box=ROUNDED,
            padding=(0, 1),
        )

        elements: list[RenderableType] = [header]
        if self.tasks:
            elements.append(task_table)
        elements.append(log_panel)

        return Panel(
            Group(*elements),
            title=Text("Leader 模式", style="bold cyan"),
            title_align="left",
            border_style="cyan",
            box=ROUNDED,
            padding=(0, 1),
        )


class StreamRenderer:
    """渲染流式输出的思考过程、正文内容与工具准备状态。"""

    def __init__(self):
        self.thinking_lines: list[str] = [""]
        self.thinking_total_chars: int = 0
        self.content_buffer: list[str] = []
        self.tool_status: Optional[str] = None
        self.tool_args_chars: int = 0
        self.started_at: float = time.monotonic()
        self.spinner = Spinner("line", style="cyan")
        self.finished: bool = False
        self._content_version: int = 0
        self._rendered_version: int = -1
        self._cached_markdown: Optional[Markdown] = None

    def mark_finished(self):
        self.finished = True

    def update_thinking(self, chunk: str):
        if not chunk:
            return
        self.thinking_total_chars += len(chunk)
        self.thinking_lines[-1] += _sanitize_console_text(chunk)
        if "\n" in self.thinking_lines[-1]:
            parts = self.thinking_lines[-1].split("\n")
            self.thinking_lines.pop()
            self.thinking_lines.extend(parts)
        if len(self.thinking_lines) > 50:
            self.thinking_lines = self.thinking_lines[-50:]

    def update_content(self, chunk: str):
        self.content_buffer.append(chunk)
        self._content_version += 1

    def update_tool(self, tool_name: str, args_chunk: str):
        self.tool_status = tool_name
        if args_chunk:
            self.tool_args_chars += len(args_chunk)

    def __rich__(self) -> RenderableType:
        renderables: list[RenderableType] = []
        elapsed = max(0, int(time.monotonic() - self.started_at))

        if self.thinking_total_chars == 0 and not self.content_buffer and not self.tool_status:
            if self.finished:
                return Group()
            wait_row = Table.grid(padding=0)
            wait_row.add_column(no_wrap=True)
            wait_row.add_column(no_wrap=True, overflow="crop")
            wait_row.add_row(self.spinner, Text(f" 等待模型响应... ({elapsed}s)", style="dim"))
            return wait_row

        if self.thinking_total_chars > 0:
            if self.content_buffer or self.tool_status or self.finished:
                thinking_panel = Panel(
                    Text(f"已思考 {self.thinking_total_chars} 字", style="dim"),
                    title=Text("思考过程（已完成）", style="dim"),
                    border_style="dim",
                    box=ROUNDED,
                    title_align="left",
                    padding=(0, 1),
                )
                renderables.append(thinking_panel)
            else:
                visible_lines = [line for line in self.thinking_lines if line]
                if len(visible_lines) > 6:
                    display_text = "...\n" + "\n".join(visible_lines[-6:])
                else:
                    display_text = "\n".join(visible_lines)
                if display_text:
                    # 写入阶段已做歧义宽度归一化，这里使用 Text 避免方括号触发标记报错
                    thinking_panel = Panel(
                        Text(display_text, style="dim"),
                        title=Text(f"思考中（{self.thinking_total_chars} 字 | {elapsed}s）", style="yellow"),
                        border_style="yellow dim",
                        box=ROUNDED,
                        title_align="left",
                        padding=(0, 1),
                    )
                    renderables.append(thinking_panel)

        if self.content_buffer:
            if renderables:
                renderables.append(Text(""))
            if self._rendered_version != self._content_version or self._cached_markdown is None:
                self._cached_markdown = Markdown("".join(self.content_buffer))
                self._rendered_version = self._content_version
            renderables.append(self._cached_markdown)

        if self.tool_status:
            if renderables:
                renderables.append(Text(""))
            safe_name = _sanitize_console_text(_visible(self.tool_status))
            if not self.finished:
                tool_row = Table.grid(padding=0)
                tool_row.add_column(no_wrap=True)
                tool_row.add_column(no_wrap=True, overflow="crop")
                tool_row.add_row(
                    self.spinner,
                    Text(
                        f" 准备调用工具：{safe_name}（已接收 {self.tool_args_chars} 字 | {elapsed}s）",
                        style="cyan dim",
                    ),
                )
                renderables.append(tool_row)
            else:
                tool_msg = f"> 准备调用工具：{safe_name}（参数 {self.tool_args_chars} 字 | {elapsed}s）"
                renderables.append(Text(tool_msg, style="cyan dim"))

        return Group(*renderables)


class LiveStreamSession:
    """流式实时输出会话上下文管理器。"""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.renderer = StreamRenderer()
        self.live = Live(self.renderer, console=console, refresh_per_second=6, transient=False)

    def __enter__(self):
        if self.enabled:
            self.live.start(refresh=True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.enabled:
            self.renderer.mark_finished()
            self.live.stop()

    def update_thinking(self, chunk: str):
        self.renderer.update_thinking(chunk)

    def update_content(self, chunk: str):
        self.renderer.update_content(chunk)

    def update_tool(self, tool_name: str, args_chunk: str):
        self.renderer.update_tool(tool_name, args_chunk)


def build_tool_preview(
    name: str,
    args: dict,
    working_dir: str,
) -> tuple[list[str], list[tuple[str, str]]]:
    """构建工具调用的摘要信息行与带样式的变更预览行，供终端与 Web 审批共用。"""
    lines: list[str] = []
    preview_lines: list[tuple[str, str]] = []
    if name == "run_command":
        cmd_text = str(args.get("command", ""))
        lines.append(f"完整命令：{cmd_text}")
        from .tools.command_guard import preview_command_impact

        extra_details, extra_preview = preview_command_impact(cmd_text, working_dir)
        lines.extend(extra_details)
        preview_lines.extend(extra_preview)
    else:
        for key in ("file_path", "path", "directory_path", "source", "destination", "pattern", "url"):
            if key in args:
                lines.append(f"{key}：{args[key]}")
        if name == "delete_file":
            from .tools.command_guard import preview_delete_file_impact

            target = args.get("file_path") or args.get("path") or ""
            extra_details, extra_preview = preview_delete_file_impact(str(target), working_dir)
            lines.extend(extra_details)
            preview_lines.extend(extra_preview)
        elif name == "write_file":
            target = args.get("file_path") or args.get("path")
            new_content = args.get("content")
            if isinstance(target, str) and target:
                target_path = Path(target)
                if not target_path.is_absolute():
                    target_path = Path(working_dir) / target
                exists = target_path.exists()
                lines.append("操作类型：覆盖已有文件" if exists else "操作类型：创建文件")
                if exists and isinstance(new_content, str):
                    try:
                        if target_path.is_file() and target_path.stat().st_size <= 100_000:
                            from .codebase.encoding import decode_preview

                            old_text = decode_preview(target_path.read_bytes())
                            preview_lines = _build_diff_preview(old_text, new_content, max_lines=20)
                    except OSError:
                        pass
                elif not exists and isinstance(new_content, str):
                    raw_lines = new_content.splitlines()
                    lines.append(f"写入行数：{len(raw_lines)}")
                    for sample in raw_lines[:10]:
                        preview_lines.append((f"+ {_visible(sample[:120])}", "green"))
                    if len(raw_lines) > 10:
                        preview_lines.append((f"... 其余 {len(raw_lines) - 10} 行已省略", "dim"))
        elif name == "edit_file":
            edits = args.get("edits")
            if isinstance(edits, list) and edits:
                lines.append(f"批量编辑段数：{len(edits)}")
                for idx, item in enumerate(edits, 1):
                    if not isinstance(item, dict):
                        continue
                    old_text = item.get("old_content") if "old_content" in item else item.get("old_str")
                    new_text = item.get("new_content") if "new_content" in item else item.get("new_str")
                    if isinstance(old_text, str) and isinstance(new_text, str):
                        if len(preview_lines) >= 24:
                            preview_lines.append(("... 其余编辑预览已省略", "dim"))
                            break
                        preview_lines.append((f"--- 第 {idx} 处 ---", "cyan"))
                        seg = _build_diff_preview(old_text, new_text, max_lines=max(2, 24 - len(preview_lines)))
                        preview_lines.extend(seg)
            else:
                old_text = args.get("old_content") if "old_content" in args else args.get("old_str")
                new_text = args.get("new_content") if "new_content" in args else args.get("new_str")
                if isinstance(old_text, str) and isinstance(new_text, str):
                    preview_lines = _build_diff_preview(old_text, new_text, max_lines=24)
    return lines, preview_lines


class HydraUI:
    """Hydra Code 统一终端界面管理器。"""

    def __init__(self, *, _is_default_proxy: bool = False):
        self._is_default_proxy = _is_default_proxy
        self._thinking = False
        self._monitor: Optional[Live] = None
        self._monitor_obj: Any = None

    def __getattribute__(self, name: str) -> Any:
        # 仅全局默认实例在 ContextVar 生效时转发，保留 isinstance 与 patch.object 兼容性
        if name != "_is_default_proxy" and not name.startswith("__"):
            if object.__getattribute__(self, "_is_default_proxy"):
                active = _CURRENT_UI.get()
                if active is not None:
                    return getattr(active, name)
        return object.__getattribute__(self, name)

    @property
    def is_monitor_active(self) -> bool:
        return self._monitor is not None

    def log_monitor(self, message: str) -> None:
        if self._monitor_obj is not None and hasattr(self._monitor_obj, "add_log"):
            self._monitor_obj.add_log(message)

    def print_todo_list(self, todo_list: TodoList) -> None:
        if self.is_monitor_active:
            total = len(todo_list.items)
            completed = sum(1 for item in todo_list.items if item.status == TaskStatus.COMPLETED)
            self.log_monitor(f"更新任务清单 ({completed}/{total})")
        elif todo_list.items:
            console.print(TodoListRenderer(todo_list))

    def create_live_session(self) -> LiveStreamSession:
        # 监控面板活跃时禁止再嵌套第二个 Live
        return LiveStreamSession(enabled=self._monitor is None)

    def create_parallel_monitor(self, title: str = "并行执行") -> ParallelMonitor:
        monitor = ParallelMonitor()
        monitor.title = title
        return monitor

    def create_leader_monitor(self, leader_role: str = "Leader", max_rounds: Optional[int] = None) -> LeaderMonitor:
        monitor = LeaderMonitor()
        monitor.leader_role = leader_role
        monitor.max_rounds = max_rounds
        return monitor

    def print_banner(self):
        ascii_logo = (
            " _    _           _              _____          _\n"
            "| |  | |         | |            / ____|        | |\n"
            "| |__| |_   _  __| |_ __ __ _  | |     ___   __| | ___\n"
            "|  __  | | | |/ _` | '__/ _` | | |    / _ \\ / _` |/ _ \\\n"
            "| |  | | |_| | (_| | | | (_| | | |___| (_) | (_| |  __/\n"
            "|_|  |_|\\__, |\\__,_|_|  \\__,_|  \\_____\\___/ \\__,_|\\___|\n"
            "         __/ |\n"
            "        |___/"
        )
        body = Text.assemble(
            (ascii_logo, "bold cyan"),
            ("\n\n", ""),
            ("Hydra Code", "bold white"),
            ("  |  动态多模型 AI 编程助手", "dim"),
        )
        console.print(Panel(body, border_style="cyan", box=ROUNDED, padding=(1, 3)))

    def print_welcome(
        self,
        working_dir: str | Path,
        mode_label: str,
        roles: list[str],
        instruction_files: Optional[list[str]] = None,
    ):
        grid = Table(box=None, show_header=False, padding=(0, 1))
        grid.add_column("键", style="dim", no_wrap=True)
        grid.add_column("值")
        grid.add_row("工作目录", Text(_visible(str(working_dir)), style="cyan"))
        grid.add_row("当前模式", Text(_visible(mode_label), style="bold green"))
        grid.add_row("可用角色", Text(", ".join(roles) if roles else "未配置", style="white" if roles else "yellow"))
        if instruction_files:
            grid.add_row("项目规范", Text(", ".join(instruction_files), style="green"))
        grid.add_row("常用提示", Text("/help 查看命令 | Tab 补全命令与 @文件 | Alt+Enter / Ctrl+J 换行", style="dim"))
        console.print(Panel(grid, title=Text("会话就绪", style="bold cyan"), title_align="left", border_style="cyan dim", box=ROUNDED, padding=(0, 1)))

    def print_goodbye(self):
        console.print(Panel(Text("再见，会话已自动保存。", style="cyan"), border_style="cyan dim", box=ROUNDED, padding=(0, 2)))

    def print_turn_header(self, title: str):
        console.print()
        console.print(Rule(Text(_sanitize_console_text(_visible(title)), style="bold cyan"), style="cyan dim", align="left"))

    def print_turn_footer(self, elapsed: float, stats_obj: Any = None, extra: str = ""):
        parts: list[str] = [f"完成 | 耗时 {elapsed:.1f}s"]
        if stats_obj is not None and getattr(stats_obj, "total_calls", 0) > 0:
            parts.append(f"调用 {stats_obj.total_calls} 次")
            has_tokens = (
                getattr(stats_obj, "total_prompt_tokens", 0)
                + getattr(stats_obj, "total_completion_tokens", 0)
                > 0
                or getattr(stats_obj, "total_tokens_estimate", 0) > 0
            )
            if has_tokens and hasattr(stats_obj, "format_total_tokens"):
                parts.append(f"Tokens: {stats_obj.format_total_tokens()}")
            if hasattr(stats_obj, "format_cost"):
                cost_str = stats_obj.format_cost()
                if cost_str:
                    parts.append(f"费用 {cost_str}")
        if extra:
            parts.append(_sanitize_console_text(extra))
        console.print(Text("- " + " | ".join(parts), style="dim"))

    def print_thinking(self, thought: str):
        console.print(Text(f"- {_sanitize_console_text(_visible(thought))}", style="dim"))
        self._thinking = True

    def clear_thinking(self):
        self._thinking = False

    @contextmanager
    def live_monitor(self, monitor, refresh_per_second: int):
        # 统一使用全局 console，监控期间自动禁用嵌套的流式输出会话并拦截零散工具输出
        self._monitor_obj = monitor
        self._monitor = Live(monitor, console=console, refresh_per_second=refresh_per_second)
        self._monitor.start(refresh=True)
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
            self._monitor.stop()
            self._monitor = None
            self._monitor_obj = None

    async def confirm_tool(self, role: str, name: str, args: dict, working_dir: str) -> bool | str:
        live = self._monitor
        if live:
            live.transient = True
            live.stop()
        try:
            # 输入线程提示期间，通过 Rich 线程局部缓冲暂存事件循环线程的其他输出
            with console:
                return await asyncio.to_thread(self._ask_tool, role, name, args, working_dir)
        except (EOFError, KeyboardInterrupt, OSError, RuntimeError, ValueError):
            console.print("\n[yellow]未收到确认。[/yellow]")
            return False
        finally:
            if live:
                # 重新创建 Live 实例，避免复用确认前残留的光标位置
                self._monitor = Live(
                    live.get_renderable(),
                    console=live.console,
                    refresh_per_second=live.refresh_per_second,
                )
                self._monitor.start(refresh=True)

    async def ask_user(
        self,
        role: str,
        question: str,
        options: Optional[list[str]] = None,
        default_assumption: str = "",
    ) -> str:
        """在安全暂停监控面板的前提下向用户发起按需澄清提问。"""
        live = self._monitor
        if live:
            live.transient = True
            live.stop()
        try:
            with console:
                return await asyncio.to_thread(
                    self._prompt_user_question, role, question, options, default_assumption
                )
        except (EOFError, OSError, RuntimeError, ValueError):
            if default_assumption and default_assumption.strip():
                return f"（未收到用户输入，采用默认方案：{default_assumption.strip()}）"
            return "（未收到用户输入，请采用最合理的默认方案继续）"
        finally:
            if live:
                self._monitor = Live(
                    live.get_renderable(),
                    console=live.console,
                    refresh_per_second=live.refresh_per_second,
                )
                self._monitor.start(refresh=True)

    def _prompt_user_question(
        self,
        role: str,
        question: str,
        options: Optional[list[str]] = None,
        default_assumption: str = "",
    ) -> str:
        safe_role = _sanitize_console_text(_visible(role))
        body = Text()
        body.append(_sanitize_console_text(_visible(question.strip())))
        clean_options = [str(opt).strip() for opt in (options or []) if str(opt).strip()]
        if clean_options:
            body.append("\n")
            for idx, opt in enumerate(clean_options, 1):
                body.append(f"\n  {idx}. {_sanitize_console_text(_visible(opt))}", style="cyan")
        if default_assumption and default_assumption.strip():
            body.append(
                f"\n\n默认方案（直接回车采用）：{_sanitize_console_text(_visible(default_assumption.strip()))}",
                style="dim",
            )
        body.overflow = "fold"
        console.print(Panel(
            body,
            title=Text(f"需求确认 ({safe_role})", style="bold cyan"),
            title_align="left",
            border_style="cyan",
            box=ROUNDED,
            padding=(0, 1),
        ))
        prompt_label = "请输入选项编号或直接回复（回车=默认）: " if clean_options else "请回复（回车=采用默认方案）: "
        console.print(Text(prompt_label, style="bold cyan"), end="")
        raw = console.input("").strip()
        if not raw:
            if default_assumption and default_assumption.strip():
                return f"（用户采用默认方案：{default_assumption.strip()}）"
            if clean_options:
                return clean_options[0]
            return "（用户未补充，请采用最合理的默认方案继续）"
        if clean_options and raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(clean_options):
                return clean_options[idx - 1]
        return raw

    async def prompt_loop_intervention(
        self,
        role: str,
        step: int,
        reason: str,
        stats_summary: str = "",
    ) -> tuple[str, str]:
        """二级环路/停滞触发时暂停监控面板并交还控制权给用户。"""
        live = self._monitor
        if live:
            live.transient = True
            live.stop()
        try:
            with console:
                return await asyncio.to_thread(
                    self._prompt_loop_action, role, step, reason, stats_summary
                )
        except (EOFError, OSError, RuntimeError, ValueError):
            return "abort", ""
        finally:
            if live:
                self._monitor = Live(
                    live.get_renderable(),
                    console=live.console,
                    refresh_per_second=live.refresh_per_second,
                )
                self._monitor.start(refresh=True)

    def _prompt_loop_action(
        self,
        role: str,
        step: int,
        reason: str,
        stats_summary: str = "",
    ) -> tuple[str, str]:
        safe_role = _sanitize_console_text(_visible(role))
        lines = [
            f"当前角色：{safe_role}  |  已运行：第 {step} 轮",
            f"触发原因：{_sanitize_console_text(_visible(reason))}",
        ]
        if stats_summary and stats_summary.strip():
            lines.append(f"当前统计：{_sanitize_console_text(_visible(stats_summary.strip()))}")
        lines.extend([
            "",
            "可选操作：",
            "  回车 / 1 - 继续执行",
            "  s / 2    - 立即总结并收尾",
            "  q / 3    - 中止本轮任务",
            "  直接输入补充指示并回车 - 调整方向后继续",
        ])
        body = Text("\n".join(lines))
        body.overflow = "fold"
        console.print(Panel(
            body,
            title=Text("检测到疑似循环或停滞", style="bold yellow"),
            title_align="left",
            border_style="yellow",
            box=ROUNDED,
            padding=(0, 1),
        ))
        console.print(Text("请选择操作或输入补充指示 [回车=继续 / s=收尾 / q=中止]: ", style="bold yellow"), end="")
        raw = console.input("").strip()
        lowered = raw.lower()
        if lowered in ("", "1", "c", "continue"):
            return "continue", ""
        if lowered in ("2", "s", "stop", "finish"):
            return "finish", ""
        if lowered in ("3", "q", "quit", "abort"):
            return "abort", ""
        return "guide", raw

    async def confirm_plan_execution(self, plan_text: str) -> tuple[str, str]:
        """展示规划完成确认框，返回 `(execute|revise|cancel, 修订意见)`。"""
        live = self._monitor
        if live:
            live.transient = True
            live.stop()
        try:
            with console:
                return await asyncio.to_thread(self._prompt_plan_decision, plan_text)
        except (EOFError, OSError, RuntimeError, ValueError):
            return "cancel", ""
        finally:
            if live:
                self._monitor = Live(
                    live.get_renderable(),
                    console=live.console,
                    refresh_per_second=live.refresh_per_second,
                )
                self._monitor.start(refresh=True)

    def _prompt_plan_decision(self, plan_text: str) -> tuple[str, str]:
        preview = _sanitize_console_text(_visible((plan_text or "").strip()))
        body = Text()
        body.append("已生成只读调研方案，请选择下一步操作：\n", style="bold")
        if preview:
            first_line = next((line.strip() for line in preview.splitlines() if line.strip()), "")
            if first_line:
                body.append(f"方案摘要：{_clip_line(first_line, max_chars=80)}\n", style="dim")
        body.append("  回车 / y - 退出规划态并立即执行该方案\n", style="green")
        body.append("  n / q    - 取消并返回主提示符\n", style="dim")
        body.append("  直接输入修改意见并回车 - 保持只读态继续修订方案", style="cyan")
        body.overflow = "fold"
        console.print(Panel(
            body,
            title=Text("执行计划确认", style="bold cyan"),
            title_align="left",
            border_style="cyan",
            box=ROUNDED,
            padding=(0, 1),
        ))
        console.print(Text("是否按此方案立即执行？[Y=执行 / 输入修改意见继续规划 / n=取消]: ", style="bold cyan"), end="")
        raw = console.input("").strip()
        lowered = raw.lower()
        if lowered in ("", "y", "yes"):
            return "execute", ""
        if lowered in ("n", "no", "q", "quit", "cancel"):
            return "cancel", ""
        return "revise", raw

    def _ask_tool(self, role: str, name: str, args: dict, working_dir: str) -> bool | str:
        from .tools.base import assess_tool_risk, get_session_allow_scope

        risk_level, risk_reason = assess_tool_risk(name, args, working_dir)
        _, scope_label = get_session_allow_scope(name, args)
        detail_lines, preview_lines = build_tool_preview(name, args, working_dir)
        lines = [f"请求角色：{role}", f"执行工具：{name}", f"工作目录：{working_dir}", *detail_lines]

        details = Text()
        if risk_level == "high":
            details.append(f"[!] 高危预警：{_sanitize_console_text(_visible(risk_reason))}\n", style="bold red")
        details.append("\n".join(_sanitize_console_text(_visible(line)) for line in lines))
        details.overflow = "fold"
        if preview_lines:
            details.append("\n变更预览：\n", style="bold")
            for idx, (text, style) in enumerate(preview_lines):
                if idx > 0:
                    details.append("\n")
                details.append(_sanitize_console_text(text), style=style)

        if risk_level == "high":
            console.print(Panel(
                details,
                title=Text("[!] 高危操作确认", style="bold red"),
                title_align="left",
                border_style="bold red",
                box=ROUNDED,
                padding=(0, 1),
            ))
            return self.print_confirm(
                "确认执行此高危操作？",
                default=False,
                allow_session=False,
            )

        console.print(Panel(
            details,
            title=Text("工具执行确认", style="bold yellow"),
            title_align="left",
            border_style="yellow",
            box=ROUNDED,
            padding=(0, 1),
        ))
        allow_hint = f"本会话允许{scope_label}" if name == "run_command" else "本会话允许此类"
        return self.print_confirm(
            f"是否允许执行？（回车=本次，a={allow_hint}，n=拒绝）",
            default=True,
            allow_session=True,
        )

    def print_tool_start(
        self,
        tool_name: str,
        args: dict,
        role: str = "",
        *,
        call_id: str = "",
    ):
        prefix = f"[{role}] " if role else ""
        if self.is_monitor_active:
            # 监控面板活跃时仅记录精简状态，不回显命令正文或文件内容
            self.log_monitor(f"{prefix}执行 {tool_name}")
            return
        target = next((args[key] for key in (
            "command", "file_path", "path", "directory_path", "source", "pattern", "url"
        ) if key in args), "")
        console.print(Text(f"  > {prefix}{tool_name} {_clip_line(str(target), max_chars=80)}", style="cyan"))

    def print_tool_result(
        self,
        tool_name: str,
        success: bool,
        output: str = "",
        role: str = "",
        *,
        call_id: str = "",
    ):
        prefix = f"[{role}] " if role else ""
        icon = "✓" if success else "✗"
        if self.is_monitor_active:
            self.log_monitor(f"{prefix}{icon} {tool_name}")
            return
        status_style = "green" if success else "red"
        console.print(Text.assemble(
            ("  ", ""),
            (icon, status_style),
            (f" {prefix}{tool_name}", "dim" if success else "red"),
        ))
        if not success and output:
            first_line = next((line for line in output.splitlines() if line.strip()), "")
            if first_line:
                console.print(Text(f"    {_clip_line(first_line, max_chars=100)}", style="dim"))

    def print_phase(self, phase: str, description: str = "") -> None:
        console.print()
        console.print(Rule(Text(f"> {_sanitize_console_text(_visible(phase))}", style="bold cyan"), style="cyan dim", align="left"))
        if description:
            console.print(Text(f"  {_sanitize_console_text(_visible(description))}", style="dim"))

    def print_module_status(self, modules: list[dict]):
        table = Table(box=None, show_header=False, padding=(0, 1))
        table.add_column("状态", width=2)
        table.add_column("模块")
        table.add_column("角色", style="cyan")
        for m in modules:
            if m.get("completed"):
                icon, style = "✓", "green"
            elif m.get("in_progress"):
                icon, style = "*", "yellow"
            else:
                icon, style = "-", "dim"
            table.add_row(
                Text(icon, style=style),
                Text(_sanitize_console_text(_visible(str(m.get("name", ""))))),
                Text(_sanitize_console_text(_visible(str(m.get("role", ""))))),
            )
        console.print(Panel(
            table,
            title=Text("模块列表", style="bold cyan"),
            title_align="left",
            border_style="cyan",
            box=ROUNDED,
            padding=(0, 1),
        ))

    def print_confirm(
        self,
        message: str = "是否继续？",
        *,
        default: bool = True,
        allow_session: bool = False,
    ) -> bool | str:
        if allow_session:
            while True:
                console.print(Text(f"{message} [Y/a/n]: ", style="bold yellow"), end="")
                raw = console.input("").strip().lower()
                if raw in ("", "y", "yes"):
                    return "once"
                if raw in ("a", "all", "always"):
                    return "session"
                if raw in ("n", "no"):
                    return False
                console.print("[dim]请输入 y/回车（本次）、a（本会话允许此类）或 n（拒绝）。[/dim]")
        if not default:
            console.print(Text(f"{message} [y/N]: ", style="bold red"), end="")
            raw = console.input("").strip().lower()
            return raw in ("y", "yes")
        return Confirm.ask(
            Text(f"{message} [Y/n]", style="bold yellow"),
            console=console,
            default=True,
            show_choices=False,
            show_default=False,
        )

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
        return

    def print_error(self, error: str):
        lines = [_clip_line(line, max_chars=100) for line in error.splitlines()[:10]]
        console.print(Panel(
            Text("\n".join(lines), style="red"),
            title=Text("✗ 错误", style="bold red"),
            title_align="left",
            border_style="red",
            box=ROUNDED,
            padding=(0, 1),
        ))

    def print_stats(self, stats_data: dict):
        table = Table(box=None, show_header=False, padding=(0, 1))
        table.add_column("指标", style="dim", no_wrap=True)
        table.add_column("数值", style="cyan")
        for k, v in stats_data.items():
            table.add_row(Text(_visible(str(k))), Text(_visible(str(v))))
        console.print(Panel(
            table,
            title=Text("运行统计", style="bold cyan"),
            title_align="left",
            border_style="cyan",
            box=ROUNDED,
            padding=(0, 1),
        ))


ui = HydraUI(_is_default_proxy=True)


def emit_runtime_log(
    message: str,
    *,
    level: str = "info",
    category: str = "system",
    role: str = "",
    task_id: str = "",
    detail: str = "",
) -> None:
    """安全上报结构化运行时日志，CLI 默认静默，Web 适配器实时推入日志看板。"""
    fn = getattr(ui, "emit_log", None)
    if not callable(fn):
        return
    try:
        fn(
            message,
            level=level,
            category=category,
            role=role,
            task_id=task_id,
            detail=detail,
        )
    except Exception:
        pass
