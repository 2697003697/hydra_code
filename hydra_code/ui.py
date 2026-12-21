"""
 UI 组件风格。
"""

import asyncio
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Deque, Optional

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Confirm
from rich.text import Text
from rich.box import ROUNDED
from rich.spinner import Spinner
from rich.table import Table
from .todo import TodoList, TaskStatus

console = Console()


def _visible(text: str) -> str:
    """Display control characters literally, never as terminal instructions."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


class TodoListRenderer:
    """Renders a simple Todo List."""
    def __init__(self, todo_list: TodoList):
        self.todo_list = todo_list
        
    def __rich__(self) -> RenderableType:
        table = Table(box=None, show_header=False, padding=(0, 2))
        table.add_column("Status", width=3)
        table.add_column("Task")
        
        for item in self.todo_list.items:
            status_icon = "○"  # Pending
            style = "dim"
            
            if item.status == TaskStatus.IN_PROGRESS:
                status_icon = "●"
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
                
            table.add_row(Text(status_icon, style=style), Text(item.content, style=style))
            
        return Panel(
            table,
            title=f"[bold]{self.todo_list.title}[/bold]",
            border_style="cyan",
            box=ROUNDED,
            padding=(0, 1)
        )


class ParallelMonitor:
    """Renders parallel execution status with scrolling logs."""
    def __init__(self):
        self.logs: Deque[str] = deque(maxlen=3)
        self.tasks: dict[str, str] = {}
        self.spinner = Spinner("dots", style="cyan")
        self.title = "Parallel Execution"

    def add_log(self, message: str):
        self.logs.append(message)

    def update_task(self, name: str, status: str):
        self.tasks[name] = status

    def __rich__(self) -> RenderableType:
        # 1. Task Status Table
        task_table = Table(box=None, show_header=False, padding=(0, 2))
        task_table.add_column("Status", width=3)
        task_table.add_column("Task")
        task_table.add_column("State", style="dim")
        
        sorted_tasks = sorted(self.tasks.items())
        for name, status in sorted_tasks:
            if "Completed" in status or "Done" in status:
                icon = Text("✓", style="green")
            elif "Failed" in status:
                icon = Text("✗", style="red")
            else:
                icon = self.spinner
                
            task_table.add_row(icon, name, status)
            
        # 2. Log Panel (last 3 lines)
        log_content = "\n".join(self.logs) if self.logs else "[dim]Waiting for logs...[/dim]"
        log_panel = Panel(
            Text(log_content, style="dim"),
            title=f"[cyan]{self.title}[/cyan]",
            border_style="cyan dim",
            box=ROUNDED,
            height=5, # 3 lines content + 2 border
            padding=(0, 1)
        )
        
        return Group(
            Panel(task_table, title="[bold]Active Tasks[/bold]", border_style="blue", box=ROUNDED),
            log_panel
        )


class LeaderMonitor:
    """Renders leader-worker execution status with task tracking and activity log."""
    def __init__(self):
        self.logs: Deque[str] = deque(maxlen=5)
        self.tasks: dict[str, dict] = {}  # task_id -> {desc, worker, status}
        self.current_round: int = 0
        self.max_rounds: int = 15
        self.leader_role: str = "Leader"
        self.phase: str = "Initializing"
        self.spinner = Spinner("dots", style="cyan")
        self.start_time: float = 0.0

    def add_log(self, message: str):
        self.logs.append(message)

    def update_round(self, current: int, max_rounds: int = 15):
        self.current_round = current
        self.max_rounds = max_rounds

    def set_phase(self, phase: str):
        self.phase = phase

    def add_task(self, task_id: str, desc: str, worker: str, status: str = "pending"):
        self.tasks[task_id] = {"desc": desc, "worker": worker, "status": status}

    def update_task(self, task_id: str, status: str):
        if task_id in self.tasks:
            self.tasks[task_id]["status"] = status

    def __rich__(self) -> RenderableType:
        import time
        elapsed = int(time.time() - self.start_time) if self.start_time else 0
        elapsed_str = f"{elapsed // 60}m {elapsed % 60}s" if elapsed >= 60 else f"{elapsed}s"

        # Header
        progress = f"Round {self.current_round}/{self.max_rounds}" if self.current_round > 0 else "Starting..."
        header_parts: list = [
            (self.leader_role, "bold"),
            f"  {progress}  ",
            (f"({elapsed_str})", "dim"),
        ]
        if self.phase:
            header_parts.extend([("\n", ""), (self.phase, "dim")])
        header = Text.assemble(*header_parts)

        # Task table
        task_table = Table(box=None, show_header=True, padding=(0, 1))
        task_table.add_column("", width=3)
        task_table.add_column("Task", ratio=3)
        task_table.add_column("Worker", ratio=1)
        task_table.add_column("Status", ratio=1)

        for tid, info in sorted(self.tasks.items()):
            status = info["status"]
            if status in ("completed", "reviewed"):
                icon = Text("✓", style="green")
                status_style = "green"
            elif status == "failed":
                icon = Text("✗", style="red")
                status_style = "red"
            elif status == "running":
                icon = self.spinner
                status_style = "yellow"
            else:
                icon = Text("○", style="dim")
                status_style = "dim"

            desc_short = info["desc"][:50] + ("..." if len(info["desc"]) > 50 else "")
            task_table.add_row(icon, desc_short, info["worker"], Text(status, style=status_style))

        # Log panel
        log_content = "\n".join(self.logs) if self.logs else "[dim]Waiting...[/dim]"
        log_panel = Panel(
            Text.from_ansi(log_content) if any("\x1b" in l for l in self.logs) else Text(log_content, style="dim"),
            title="[cyan]Activity[/cyan]",
            border_style="cyan dim",
            box=ROUNDED,
            height=7,
            padding=(0, 1)
        )

        # Combine
        if self.tasks:
            content = Group(
                header,
                task_table,
                log_panel
            )
        else:
            content = Group(
                header,
                log_panel
            )

        return Panel(
            content,
            title="[bold cyan]Leader Mode[/bold cyan]",
            border_style="cyan",
            box=ROUNDED,
            padding=(0, 1)
        )


class StreamRenderer:
    """Renders streaming output with thinking and content blocks."""
    def __init__(self):
        self.thinking_lines: list[str] = [""]
        self.thinking_total_chars: int = 0
        self.content_buffer: list[str] = []
        self.tool_status: Optional[str] = None
        self.tool_args_buffer: list[str] = []

    def update_thinking(self, chunk: str):
        if not chunk:
            return
        self.thinking_total_chars += len(chunk)

        # Append chunk to the last line
        self.thinking_lines[-1] += chunk

        # If the last line contains newlines, split it
        if '\n' in self.thinking_lines[-1]:
            parts = self.thinking_lines[-1].split('\n')
            self.thinking_lines.pop() # Remove the incomplete last line
            self.thinking_lines.extend(parts)

        # Keep only the last 50 lines to prevent memory/performance issues
        if len(self.thinking_lines) > 50:
            self.thinking_lines = self.thinking_lines[-50:]

    def update_content(self, chunk: str):
        self.content_buffer.append(chunk)

    def update_tool(self, tool_name: str, args_chunk: str):
        self.tool_status = tool_name
        self.tool_args_buffer.append(args_chunk)

    def __rich__(self) -> RenderableType:
        renderables = []
        
        # Render Thinking Block
        if self.thinking_total_chars > 0:
            # If we have content, collapse the thinking block
            if self.content_buffer:
                thinking_text = f"Thinking process completed ({self.thinking_total_chars} chars)."
                thinking_panel = Panel(
                    Text(thinking_text, style="dim"),
                    title="[yellow]🤔 Thinking[/yellow]",
                    border_style="yellow dim",
                    box=ROUNDED,
                    title_align="left",
                    padding=(0, 1)
                )
                renderables.append(thinking_panel)
            else:
                # While thinking, show the last few lines (scrolling window)
                # Filter out empty strings except maybe the last one if typing
                visible_lines = [line for line in self.thinking_lines if line]
                
                # Take last 20 non-empty lines
                if len(visible_lines) > 20:
                    display_text = "...\n" + "\n".join(visible_lines[-20:])
                else:
                    display_text = "\n".join(visible_lines)
                    
                if display_text:
                    thinking_panel = Panel(
                        display_text,
                        title="[yellow]🤔 Thinking[/yellow]",
                        border_style="yellow",
                        box=ROUNDED,
                        title_align="left",
                        padding=(0, 1)
                    )
                    renderables.append(thinking_panel)
            
        # Render Content
        if self.content_buffer:
            if renderables:
                renderables.append(Text(" "))
            content_text = "".join(self.content_buffer)
            renderables.append(Markdown(content_text))
            
        # Render Tool Status
        if self.tool_status:
            if renderables:
                renderables.append(Text(" "))

            tool_msg = f"Preparing tool call: {self.tool_status}..."

            total_chars = sum(len(c) for c in self.tool_args_buffer)
            if total_chars > 0:
                tool_msg += f" ({total_chars} chars received)"

            renderables.append(Panel(
                Text(tool_msg, style="cyan dim"),
                border_style="cyan dim",
                box=ROUNDED,
                padding=(0, 1)
            ))

        return Group(*renderables)


class LiveStreamSession:
    """Context manager for a live streaming session."""
    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.renderer = StreamRenderer()
        self.live = Live(self.renderer, console=console, refresh_per_second=10, transient=False)
        
    def __enter__(self):
        if self.enabled:
            self.live.start()
        return self
        
    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.enabled:
            self.live.stop()
        
    def update_thinking(self, chunk: str):
        self.renderer.update_thinking(chunk)
        
    def update_content(self, chunk: str):
        self.renderer.update_content(chunk)

    def update_tool(self, tool_name: str, args_chunk: str):
        self.renderer.update_tool(tool_name, args_chunk)


class ClaudeStyleUI:
    def __init__(self):
        self._thinking = False
        self._monitor: Optional[Live] = None
    
    def create_live_session(self) -> LiveStreamSession:
        # Never nest a second Live inside an active monitor.
        return LiveStreamSession(enabled=self._monitor is None)
    
    def create_parallel_monitor(self, title: str = "Parallel Execution") -> "ParallelMonitor":
        monitor = ParallelMonitor()
        monitor.title = title
        return monitor

    def create_leader_monitor(self, leader_role: str = "Leader", max_rounds: int = 15) -> "LeaderMonitor":
        monitor = LeaderMonitor()
        monitor.leader_role = leader_role
        monitor.max_rounds = max_rounds
        return monitor

    def print_banner(self):
        banner = r"""
[bold blue]╭─────────────────────────────────────────────────────────────────╮[/bold blue]
[bold blue]│[/bold blue]                                                                 [bold blue]│ [/bold blue]
[bold blue]│[/bold blue]    [bold cyan]  _    _           _              _____          _       [/bold cyan]    [bold blue]│[/bold blue]
[bold blue]│[/bold blue]    [bold cyan] | |  | |         | |            / ____|        | |      [/bold cyan]    [bold blue]│[/bold blue]
[bold blue]│[/bold blue]    [bold cyan] | |__| |_   _  __| |_ __ __ _  | |     ___   __| | ___  [/bold cyan]    [bold blue]│[/bold blue]
[bold blue]│[/bold blue]    [bold cyan] |  __  | | | |/ _` | '__/ _` | | |    / _ \ / _` |/ _ \ [/bold cyan]    [bold blue]│[/bold blue]
[bold blue]│[/bold blue]    [bold cyan] | |  | | |_| | (_| | | | (_| | | |___| (_) | (_| |  __/ [/bold cyan]    [bold blue]│[/bold blue]
[bold blue]│[/bold blue]    [bold cyan] |_|  |_|\__, |\__,_|_|  \__,_|  \_____\___/ \__,_|\___| [/bold cyan]    [bold blue]│[/bold blue]
[bold blue]│[/bold blue]    [bold cyan]          __/ |                                          [/bold cyan]    [bold blue]│[/bold blue]
[bold blue]│[/bold blue]    [bold cyan]         |___/                                           [/bold cyan]    [bold blue]│[/bold blue]
[bold blue]│[/bold blue]                                                                 [bold blue]│[/bold blue]
[bold blue]│[/bold blue]    [bold white]Hydra Code - Dynamic Multi-Model AI Coding Assistant[/bold white]         [bold blue]│[/bold blue]
[bold blue]│[/bold blue]                                                                 [bold blue]│[/bold blue]
[bold blue]╰─────────────────────────────────────────────────────────────────╯[/bold blue]
"""
        console.print(banner)
    
    def print_thinking(self, thought: str):
        if not self._thinking:
            console.print(f"[yellow]╭─ 🤔 Thinking ─{'─' * 44}[/yellow]")
            self._thinking = True
        console.print(f"[yellow]│[/yellow] [dim]{thought}[/dim]")

    def clear_thinking(self):
        if self._thinking:
            console.print("[yellow]╰──────────────────────────────────────────────────[/yellow]")
            self._thinking = False
    
    @contextmanager
    def live_monitor(self, monitor, refresh_per_second: int):
        # A single shared console; stream sessions are disabled while a monitor is active.
        self._monitor = Live(monitor, console=console, refresh_per_second=refresh_per_second)
        self._monitor.start(refresh=True)
        try:
            yield
        finally:
            self._monitor.stop()
            self._monitor = None

    async def confirm_tool(self, role: str, name: str, args: dict, working_dir: str) -> bool:
        live = self._monitor
        if live:
            live.transient = True
            live.stop()
        try:
            # Rich buffers the event-loop thread's output while the input thread prompts.
            with console:
                return await asyncio.to_thread(self._ask_tool, role, name, args, working_dir)
        except (EOFError, KeyboardInterrupt, OSError, RuntimeError, ValueError):
            console.print("\n[yellow]未收到确认。[/yellow]")
            return False
        finally:
            if live:
                # A fresh Live has no cached cursor position from before the prompt.
                self._monitor = Live(
                    live.get_renderable(), console=live.console,
                    refresh_per_second=live.refresh_per_second,
                )
                self._monitor.start(refresh=True)

    def _ask_tool(self, role: str, name: str, args: dict, working_dir: str) -> bool:
        lines = [f"请求角色：{role}", f"执行工具：{name}", f"工作目录：{working_dir}"]
        if name == "run_command":
            lines.append(f"完整命令：{args.get('command', '')}")
        else:
            for key in ("file_path", "path", "directory_path", "source", "destination", "pattern", "url"):
                if key in args:
                    lines.append(f"{key}：{args[key]}")
            if name == "write_file":
                target = args.get("file_path") or args.get("path")
                if isinstance(target, str) and target:
                    exists = (Path(working_dir) / target).exists()
                    lines.append("操作类型：覆盖已有文件" if exists else "操作类型：创建文件")
        details = Text("\n".join(_visible(line) for line in lines), overflow="fold")
        console.print(Panel(details, title="工具执行确认", border_style="yellow"))
        return self.print_confirm("是否允许执行？")

    def print_tool_start(self, tool_name: str, args: dict):
        target = next((args[key] for key in (
            "command", "file_path", "path", "directory_path", "source", "pattern", "url"
        ) if key in args), "")
        console.print(Text(f"╭─ {tool_name} {_visible(str(target))}", style="cyan"))
        if tool_name == "write_file" and isinstance(args.get("content"), str):
            lines = args["content"][:1000].splitlines()
            start = max(0, len(lines) - 12)
            for i, line in enumerate(lines[start:], start + 1):
                console.print(Text(f"│ {i:4d}  {_visible(line[:80])}", style="dim"))

    def print_tool_result(self, tool_name: str, success: bool, output: str = ""):
        for line in output.splitlines()[:8]:
            if line.strip():
                console.print(Text(f"│ {line[:90]}", style="dim"))
        status = Text("✓", style="green") if success else Text("✗", style="red")
        console.print(Text.assemble("╰─ ", status, f" {tool_name}", style="cyan"))

    def print_phase(self, phase: str, description: str = ""):
        phase_icons = {
            "架构设计": "🏗️",
            "并行实现": "⚡",
            "整合验证": "🔗",
        }
        icon = phase_icons.get(phase, "▶")
        
        console.print()
        console.print(f"[bold blue]╭─ {icon} {phase} ─{'─' * (45 - len(phase))}[/bold blue]")
        if description:
            console.print(f"[bold blue]│[/bold blue] [dim]{description}[/dim]")
        console.print(f"[bold blue]╰──────────────────────────────────────────────────[/bold blue]")
    
    def print_module_status(self, modules: list[dict]):
        console.print(f"[cyan]╭─ Modules ─{'─' * 48}[/cyan]")
        for m in modules:
            status_icon = "[green]✓[/green]" if m.get("completed") else "[yellow]▶[/yellow]" if m.get("in_progress") else "[dim]○[/dim]"
            console.print(f"[cyan]│[/cyan] {status_icon} [white]{m.get('name', '')}[/white] [dim]({m.get('role', '')})[/dim]")
        console.print(f"[cyan]╰──────────────────────────────────────────────────[/cyan]")
    
    def print_confirm(self, message: str = "Continue?") -> bool:
        return Confirm.ask(
            Text(f"{message} [Y/n]", style="bold yellow"), console=console,
            default=True, show_choices=False, show_default=False,
        )
    
    def print_error(self, error: str):
        console.print()
        console.print(f"[red]╭─ ✗ Error ─{'─' * 48}[/red]")
        lines = error.split("\n")[:10]
        for line in lines:
            console.print(Text.assemble(("│", "red"), " ", line[:90]))
        console.print(f"[red]╰──────────────────────────────────────────────────[/red]")
    
    def print_stats(self, stats_data: dict):
        console.print()
        console.print(f"[yellow]╭─ 📊 Statistics ─{'─' * 42}[/yellow]")
        for k, v in stats_data.items():
            console.print(f"[yellow]│[/yellow] [cyan]{k}:[/cyan] {v}")
        console.print(f"[yellow]╰──────────────────────────────────────────────────[/yellow]")


ui = ClaudeStyleUI()
