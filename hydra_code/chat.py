"""
动态多模型协作的聊天会话管理。
"""

import json
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

from rich.box import ROUNDED
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import stats
from .clients import Message, Role, ToolCall
from .config import Config
from .codebase import WorkHistory, get_smart_context, load_project_instructions
from .memory import ConversationMemory, MessageType
from .orchestration import DynamicCoordinator, LeaderCollaborator, ModelRole
from .orchestration.loop_guard import (
    LoopDetector,
    build_loop_warning_message,
    is_interactive_terminal,
    resolve_max_turns,
)
from . import session_store
from .ui import console, ui

HISTORY_CHAR_BUDGET = 24000
TOOL_RESULT_LIMIT = 2000
KEEP_FULL_TOOL_RESULTS = 6
_MUTATING_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "delete_file",
    "move_file",
    "copy_file",
    "create_directory",
})


SYSTEM_PROMPT = """你是hydra，是一个动态多模型协作的聊天会话管理助手，可以帮助用户完成软件工程任务。

你可以使用以下工具：
- read_file: 读取文件内容 (参数: file_path, offset, limit)
- write_file: 写入文件 (参数: file_path, content) - 必须提供 file_path 和 content
- edit_file: 编辑文件 (参数: file_path, old_content, new_content, replace_all)
- list_directory: 列出目录 (参数: path)
- search_files: 搜索文件 (参数: pattern, path)
- delete_file: 删除文件或目录 (参数: file_path)
- create_directory: 创建目录 (参数: directory_path)
- move_file: 移动或重命名文件/目录 (参数: source, destination)
- copy_file: 复制文件或目录 (参数: source, destination)
- get_file_info: 获取文件元数据 (参数: file_path)
- run_command: 执行命令 (参数: command, timeout)
- search_code: 搜索代码 (参数: pattern, path, file_pattern)
- fetch_url: 读取网页内容 (参数: url, timeout, max_length, raw)

重要提示：
1. 打开文件/链接：
   - 如果用户要求"打开"文件（如浏览器查看html）或链接，请使用 run_command 工具。
   - Windows: 使用 start <path> (例如: start index.html)
   - Mac/Linux: 使用 open <path> 或 xdg-open <path>

2. 工具参数校验：
   - write_file: 必须提供 'file_path' 和 'content'。
   - file_path: 必须是完整绝对路径（如 "C:/Users/project/index.html"），不能是目录。
   - 不要使用 'path' 代替 'file_path'，除非工具定义允许。

3. 路径处理：
   - 始终使用正斜杠 '/' 或转义的反斜杠 '\\'。
   - 基于当前工作目录: {working_dir}

4. 代码编辑：
   - 使用 edit_file 进行小范围修改，提供准确的 old_content（默认要求唯一匹配）。
   - 使用 write_file 覆盖整个文件或创建新文件。

{project_instructions}

{codebase_context}

{memory_context}
"""


@dataclass
class ChatSession:
    config: Config
    working_dir: str
    messages: list[Message] = field(default_factory=list)
    coordinator: DynamicCoordinator = field(init=False)
    mode: str = field(init=False)
    leader_role: ModelRole = ModelRole.OPUS
    work_history: WorkHistory = field(default_factory=WorkHistory)
    memory: ConversationMemory = field(default_factory=ConversationMemory)
    last_error: Optional[str] = field(init=False, default=None)
    loaded_instruction_files: list[str] = field(init=False, default_factory=list)
    session_id: str = field(default_factory=session_store.generate_session_id)
    max_turns: Optional[int] = None
    interactive: Optional[bool] = None

    def _is_interactive(self) -> bool:
        return is_interactive_terminal() if self.interactive is None else bool(self.interactive)

    def _raw_max_turns(self) -> int:
        return self.config.max_turns if self.max_turns is None else self.max_turns

    def _effective_max_turns(self) -> Optional[int]:
        return resolve_max_turns(self._raw_max_turns(), interactive=self._is_interactive())

    def __post_init__(self):
        self.coordinator = DynamicCoordinator(self.config, self.working_dir, self.work_history)
        self.mode = "auto"
        if self.config.single_model_mode:
            try:
                self.mode = ModelRole(self.config.default_work_mode).value
            except ValueError:
                console.print("[yellow]默认角色无效，使用 Fast 单模型模式。[/yellow]")
                self.mode = ModelRole.FAST.value
        elif self.config.default_work_mode in ("auto", "leader", "parallel"):
            self.mode = self.config.default_work_mode
        self._setup_system_prompt()

    @property
    def available_roles(self) -> list[str]:
        return [role.value for role in self.coordinator.agents]

    @property
    def mode_label(self) -> str:
        if self.mode == "leader":
            return f"leader:{self.leader_role.value}"
        return self.mode

    @property
    def auto_approve(self) -> bool:
        return self.coordinator.tool_registry.auto_approve

    @auto_approve.setter
    def auto_approve(self, enabled: bool):
        self.coordinator.tool_registry.auto_approve = enabled is True

    async def aclose(self) -> None:
        """关闭会话持有的底层模型客户端资源。"""
        await self.coordinator.aclose()

    def save_to_store(self) -> Optional[Path]:
        """将当前会话保存到本地存储（尚无用户消息时跳过）。"""
        non_system = [m for m in self.messages if m.role != Role.SYSTEM]
        if not non_system:
            return None
        payload = {
            "working_dir": str(Path(self.working_dir).resolve()),
            "mode": self.mode,
            "leader_role": self.leader_role.value,
            "messages": [session_store.serialize_message(m) for m in non_system],
            "work_history": session_store.serialize_work_history(self.work_history),
            "memory": session_store.serialize_memory(self.memory),
        }
        try:
            return session_store.save_session(self.session_id, payload)
        except OSError:
            return None

    def load_from_store(self, ref: str = "") -> tuple[bool, str]:
        """从本地存储恢复历史会话状态。"""
        data = session_store.load_session(ref, working_dir=self.working_dir)
        if data is None:
            return False, "未找到匹配的历史会话。"
        self.session_id = str(data.get("session_id") or session_store.generate_session_id())
        self.work_history = session_store.deserialize_work_history(data.get("work_history"))
        self.memory = session_store.deserialize_memory(data.get("memory"))
        self.coordinator.reset_context(self.work_history)
        loaded_mode = str(data.get("mode") or self.mode).lower()
        if loaded_mode in ("fast", "pro", "sonnet", "opus", "auto", "leader", "parallel"):
            self.mode = loaded_mode
        try:
            self.leader_role = ModelRole(str(data.get("leader_role") or "opus").lower())
        except ValueError:
            self.leader_role = ModelRole.OPUS

        self._setup_system_prompt()
        for raw_msg in data.get("messages") or []:
            if isinstance(raw_msg, dict):
                try:
                    msg = session_store.deserialize_message(raw_msg)
                    if msg.role != Role.SYSTEM:
                        self.messages.append(msg)
                except ValueError:
                    continue
        count = sum(1 for m in self.messages if m.role != Role.SYSTEM)
        return True, f"已恢复会话 {self.session_id}（{count} 条消息，模式：{self.mode}）。"

    def _setup_system_prompt(self):
        ctx = get_smart_context(Path(self.working_dir))
        context_str = ctx.get_lightweight_context()
        instructions, loaded_files = load_project_instructions(Path(self.working_dir))
        self.loaded_instruction_files = loaded_files
        memory_context = self.memory.get_compact_history()

        system_content = SYSTEM_PROMPT.format(
            working_dir=self.working_dir,
            project_instructions=instructions,
            codebase_context=context_str,
            memory_context=memory_context,
        )

        self.messages = [Message(role=Role.SYSTEM, content=system_content)]

    async def process_message(self, user_input: str):
        self.last_error = None
        self.memory.add_message(MessageType.USER, user_input)
        self.messages.append(Message(role=Role.USER, content=user_input))

        if self.mode in ("auto", "parallel"):
            await self._process_dynamic_collaboration(user_input)
            return

        stats.reset_stats()
        self.coordinator.tool_registry.begin_turn(user_input[:60])
        if self.mode == "leader":
            await self._process_leader(user_input)
        else:
            await self._process_single_model()

    async def _process_dynamic_collaboration(self, user_input: str):
        title = "Parallel 并行协作" if self.mode == "parallel" else "Auto 动态协作"
        ui.print_turn_header(title)
        result = await self.coordinator.collaborate(
            user_input,
            memory_context=self.memory.get_compact_history(),
            parallel=self.mode == "parallel",
            memory=self.memory,
            recent_messages=self._sanitize_messages(self.messages[:-1]),
            max_turns=self._raw_max_turns(),
            interactive=self._is_interactive(),
        )

        console.print()
        if result and not self.coordinator.last_result_displayed:
            console.print(Markdown(result))
        if isinstance(result, str) and result.startswith("Error:"):
            self.last_error = result

        self.memory.add_message(MessageType.ASSISTANT, result or "")

        status = self.coordinator.get_status()
        mem_stats = self.memory.get_stats()
        ui.print_turn_footer(
            status["elapsed_time"],
            stats.get_stats(),
            extra=f"阶段 {status['phase']} | 记忆 {mem_stats['message_count']} 条",
        )

        self.messages.append(Message(
            role=Role.ASSISTANT,
            content=result or "",
        ))

    async def _process_leader(self, user_input: str):
        ui.print_turn_header(f"Leader 模式 ({self.leader_role.value})")
        started_at = time.time()

        # 读取代码库轻量上下文，并附加项目规范与已积累的对话记忆
        ctx = get_smart_context(Path(self.working_dir), self.work_history)
        context_str = ctx.get_lightweight_context()
        instructions, loaded_files = load_project_instructions(Path(self.working_dir))
        self.loaded_instruction_files = loaded_files
        if instructions:
            context_str += "\n\n" + instructions
        memory_context = self.memory.get_compact_history()
        if memory_context:
            context_str += "\n\n## 对话记忆\n" + memory_context

        leader = LeaderCollaborator(
            agents=self.coordinator.agents,
            tool_registry=self.coordinator.tool_registry,
            working_dir=self.working_dir,
            leader_role=self.leader_role,
            max_tokens=self.config.max_tokens,
            temperature=self.config.temperature,
            work_history=self.work_history,
            memory=self.memory,
            max_steps=self._raw_max_turns(),
            interactive=self._is_interactive(),
        )
        result_content = await leader.execute(user_input, context_str)

        console.print()
        console.print(Markdown(result_content))
        ui.print_turn_footer(time.time() - started_at, stats.get_stats())

        self.memory.add_message(MessageType.ASSISTANT, result_content)

        self.messages.append(Message(
            role=Role.ASSISTANT,
            content=result_content,
        ))

    async def _process_single_model(self):
        role = self.mode
        agent = self.coordinator.agents.get(ModelRole(role))

        if not agent:
            self.last_error = f"{role.upper()} 模型未配置，请检查配置"
            console.print(f"[red]{self.last_error}[/red]")
            return

        ui.print_turn_header(f"{role.upper()} 单模型")
        started_at = time.time()

        max_turns = self._effective_max_turns()
        interactive = self._is_interactive()
        loop_detector = LoopDetector()
        pending_nudge: Optional[str] = None
        wrapping_up = False
        hit_limit = False
        step = 0

        while max_turns is None or step < max_turns:
            step += 1
            stream_buffer: list[str] = []

            try:
                stats.record_call(role=role)
                with ui.create_live_session() as session:
                    def on_thinking(chunk: str):
                        session.update_thinking(chunk)

                    def on_content(chunk: str):
                        stream_buffer.append(chunk)
                        session.update_content(chunk)

                    def on_tool_update(tool_name: str, args_chunk: str):
                        session.update_tool(tool_name, args_chunk)

                    tools = [] if wrapping_up else self.coordinator.tool_registry.get_all_definitions()
                    compact_messages = self._get_compact_messages()
                    # 一级软纠偏与收尾提示仅作为瞬时消息随请求发送，不写入 self.messages 以免破坏轮次切分
                    if pending_nudge:
                        request_messages = list(compact_messages) + [
                            Message(role=Role.USER, content=pending_nudge)
                        ]
                        pending_nudge = None
                    else:
                        request_messages = compact_messages

                    response = await agent.client.chat_stream(
                        messages=request_messages,
                        tools=tools,
                        max_tokens=agent.max_tokens or self.config.max_tokens,
                        temperature=self.config.temperature,
                        on_content=on_content,
                        on_thinking=on_thinking,
                        on_tool_update=on_tool_update,
                    )
                stats.record_usage(role, getattr(response, "usage", None))

                if not (response.tool_calls or stream_buffer or response.content):
                    console.print("[yellow]模型返回了空响应，已停止。[/yellow]")
                    break

                self.memory.add_message(
                    MessageType.ASSISTANT,
                    response.content or "".join(stream_buffer),
                    tool_calls=response.tool_calls,
                )

                self.messages.append(response)

                if wrapping_up or not response.tool_calls:
                    break

                any_succeeded, any_mutated = await self._process_tool_calls(response.tool_calls)
                action, reason = loop_detector.record_turn(
                    response.tool_calls,
                    any_succeeded=any_succeeded,
                    any_mutated=any_mutated,
                )
                if action == "warn":
                    console.print(f"[yellow]检测到疑似循环/停滞，已提示模型调整策略：{reason}[/yellow]")
                    pending_nudge = build_loop_warning_message(reason, allow_ask_user=False)
                elif action == "halt":
                    if interactive:
                        s = stats.get_stats()
                        stats_summary = (
                            f"调用 {s.total_calls} 次 | Tokens: {s.format_total_tokens()}"
                            if s.total_calls > 0
                            else ""
                        )
                        choice, guidance = await ui.prompt_loop_intervention(
                            role, step, reason, stats_summary=stats_summary
                        )
                        loop_detector.reset_after_user_guidance()
                        if choice == "continue":
                            pending_nudge = "请换一种思路或工具继续推进，避免重复刚才的操作。"
                        elif choice == "guide":
                            self.messages.append(Message(role=Role.USER, content=guidance))
                            self.memory.add_message(MessageType.USER, guidance)
                        elif choice == "finish":
                            wrapping_up = True
                            pending_nudge = (
                                "请停止继续调用工具，直接用文字总结当前已完成内容、发现的问题与后续建议。"
                            )
                        else:
                            console.print("[yellow]已中止当前任务。[/yellow]")
                            break
                    else:
                        self.last_error = f"检测到循环或停滞：{reason}"
                        console.print(f"[yellow]检测到循环或停滞（{reason}），已自动停止。[/yellow]")
                        break

            except KeyboardInterrupt:
                console.print("\n[yellow]操作已取消[/yellow]")
                break
            except Exception as e:
                self.last_error = str(e)
                console.print(f"错误：{e}", style="red", markup=False)
                break
        else:
            hit_limit = True

        if hit_limit and max_turns is not None:
            console.print(f"[yellow]已达到最大轮数 ({max_turns})，任务可能未完成。[/yellow]")
        ui.print_turn_footer(time.time() - started_at, stats.get_stats())

    def _sanitize_messages(self, messages: list[Message]) -> list[Message]:
        """丢弃未闭合的 tool_calls 轮次以及孤立的工具结果消息。"""
        sanitized: list[Message] = []
        pending: set[str] = set()
        pending_idx = -1
        for msg in messages:
            if msg.role == Role.TOOL:
                if msg.tool_call_id and msg.tool_call_id in pending:
                    sanitized.append(msg)
                    pending.remove(msg.tool_call_id)
                continue

            if pending and pending_idx >= 0:
                sanitized = sanitized[:pending_idx]
                pending.clear()
                pending_idx = -1

            if msg.role == Role.ASSISTANT and msg.tool_calls:
                ids = {tc.id for tc in msg.tool_calls}
                if not all(ids) or len(ids) != len(msg.tool_calls):
                    continue
                pending = ids
                pending_idx = len(sanitized)
            sanitized.append(msg)

        if pending and pending_idx >= 0:
            sanitized = sanitized[:pending_idx]
        return sanitized

    @staticmethod
    def _message_size(msg: Message) -> int:
        size = len(msg.content or "")
        for tc in msg.tool_calls or []:
            try:
                size += len(json.dumps(tc.arguments, ensure_ascii=False))
            except (TypeError, ValueError, AttributeError):
                size += len(str(tc))
        return size

    def _get_compact_messages(self) -> list[Message]:
        """以 self.messages 为唯一来源构建模型上下文。

        始终保留系统提示词；历史超出字符预算时按整轮丢弃（绝不拆分工具调用配对）；
        当前轮完整保留，仅对较早且超长的工具结果进行截断。
        """
        msgs = self._sanitize_messages(self.messages)
        system: list[Message] = []
        body = msgs
        if msgs and msgs[0].role == Role.SYSTEM:
            system = [msgs[0]]
            body = msgs[1:]

        last_user = -1
        for i, m in enumerate(body):
            if m.role == Role.USER:
                last_user = i
        if last_user < 0:
            history, current = [], list(body)
        else:
            history, current = body[:last_user], list(body[last_user:])

        turns: list[list[Message]] = []
        for m in history:
            if m.role == Role.USER or not turns:
                turns.append([m])
            else:
                turns[-1].append(m)

        kept: list[list[Message]] = []
        used = 0
        for turn in reversed(turns):
            size = sum(self._message_size(m) for m in turn)
            if used + size > HISTORY_CHAR_BUDGET:
                break
            kept.append(turn)
            used += size
        history_msgs = [
            replace(m, reasoning_content=None) for turn in reversed(kept) for m in turn
        ]

        # 仅当早期对话确实被裁掉时，把紧凑记忆摘要注入系统提示副本（未裁剪时保持原对象不变以保护前缀缓存）
        if system and len(kept) < len(turns):
            summary_parts: list[str] = []
            if self.memory.summaries:
                summary_parts.append(f"### 历史摘要\n{self.memory.summaries[-1]}")
            if self.memory.key_decisions:
                decisions = "\n".join(f"- {d.content[:120]}" for d in self.memory.key_decisions[-5:])
                summary_parts.append(f"### 关键决策\n{decisions}")
            if self.work_history.files_created or self.work_history.files_modified:
                files_info = self.work_history.get_summary().strip()
                if files_info:
                    summary_parts.append(files_info)
            if summary_parts:
                summary_block = "\n\n## 已压缩的历史记忆\n" + "\n\n".join(summary_parts)
                system = [replace(system[0], content=(system[0].content or "") + summary_block)]

        tool_positions = [i for i, m in enumerate(current) if m.role == Role.TOOL]
        protected = set(tool_positions[-KEEP_FULL_TOOL_RESULTS:])
        for i, m in enumerate(current):
            if (m.role == Role.TOOL and i not in protected
                    and len(m.content or "") > TOOL_RESULT_LIMIT):
                current[i] = replace(
                    m, content=m.content[:TOOL_RESULT_LIMIT] + "\n...[已截断]"
                )

        return system + history_msgs + current

    async def _process_tool_calls(self, tool_calls: list[ToolCall]) -> tuple[bool, bool]:
        any_succeeded = False
        any_mutated = False
        for tool_call in tool_calls:
            result = await self.coordinator.tool_registry.execute(
                tool_call, self.working_dir, role=self.mode
            )
            if result.success:
                any_succeeded = True
                if tool_call.name in _MUTATING_TOOLS:
                    any_mutated = True
                args = tool_call.arguments
                path = args.get("file_path") or args.get("path", "")
                if tool_call.name == "write_file":
                    self.work_history.add_file_created(path)
                    if path and path not in self.memory.files_created:
                        self.memory.files_created.append(path)
                elif tool_call.name == "edit_file":
                    self.work_history.add_file_modified(path)
                    if path and path not in self.memory.files_modified:
                        self.memory.files_modified.append(path)
                elif tool_call.name == "run_command":
                    self.work_history.add_command(args.get("command", ""))

            message = result.to_message(tool_call.id)
            self.messages.append(message)
            self.memory.add_message(
                MessageType.TOOL, message.content[:500], tool_call_id=tool_call.id
            )
        return any_succeeded, any_mutated

    def clear_history(self):
        self.memory.clear()
        self.work_history = WorkHistory()
        self.coordinator.reset_context(self.work_history)
        self._setup_system_prompt()

    def get_collaboration_status(self) -> dict:
        if self.mode not in ("auto", "leader", "parallel"):
            return {"status": "unavailable"}
        status = self.coordinator.get_status()
        if self.mode != "auto":
            status["phase"] = self.mode
        status["memory"] = self.memory.get_stats()
        return status

    def show_memory_stats(self):
        mem_stats = self.memory.get_stats()
        table = Table(box=None, show_header=False, padding=(0, 1))
        table.add_column("指标", style="dim", no_wrap=True)
        table.add_column("数值", style="cyan")
        table.add_row("消息数", str(mem_stats["message_count"]))
        table.add_row("估计 Tokens", str(mem_stats["total_tokens"]))
        table.add_row("摘要数", str(mem_stats["summary_count"]))
        table.add_row("关键决策", str(mem_stats["key_decisions"]))
        table.add_row("创建文件", str(mem_stats["files_created"]))
        table.add_row("修改文件", str(mem_stats["files_modified"]))
        console.print(Panel(
            table,
            title=Text("记忆统计", style="bold cyan"),
            title_align="left",
            border_style="cyan",
            box=ROUNDED,
            padding=(0, 1),
        ))

    def set_mode(self, mode: str, leader_role: Optional[str] = None):
        if mode in ("fast", "pro", "sonnet", "opus"):
            if ModelRole(mode) not in self.coordinator.agents:
                console.print(f"[yellow]警告: {mode.upper()} 角色未配置，请检查配置文件。[/yellow]")
            console.print(f"[green]已切换到 {mode.upper()} 单模型模式[/green]")
        elif mode == "parallel":
            console.print("[green]已切换到多模型并行协作模式（强制）[/green]")
        elif mode == "leader":
            try:
                self.leader_role = ModelRole((leader_role or "opus").lower())
            except ValueError:
                self.leader_role = ModelRole.OPUS
                console.print(f"[yellow]警告：无效的 Leader 角色 '{leader_role}'，已改用 'opus'。[/yellow]")
            console.print(f"[green]已切换到 Leader-Worker 主从协作模式 (Leader: {self.leader_role.value})[/green]")
        elif mode == "auto":
            console.print("[green]已切换到自动判断模式[/green]")
        else:
            return

        self.mode = mode

