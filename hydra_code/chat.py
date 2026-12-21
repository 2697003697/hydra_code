"""
动态多模型协作的聊天会话管理。
"""

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

from rich.markdown import Markdown

from . import stats
from .clients import Message, Role, ToolCall
from .config import Config
from .codebase import WorkHistory, get_smart_context
from .memory import ConversationMemory, MessageType
from .orchestration import DynamicCoordinator, LeaderCollaborator, ModelRole
from .ui import console, ui

HISTORY_CHAR_BUDGET = 24000
TOOL_RESULT_LIMIT = 2000
KEEP_FULL_TOOL_RESULTS = 6


SYSTEM_PROMPT = """你是hydra，是一个动态多模型协作的聊天会话管理助手，可以帮助用户完成软件工程任务。

你可以使用以下工具：
- read_file: 读取文件内容 (参数: file_path, offset, limit)
- write_file: 写入文件 (参数: file_path, content) - 必须提供 file_path 和 content
- edit_file: 编辑文件 (参数: file_path, old_content, new_content)
- list_directory: 列出目录 (参数: path)
- search_files: 搜索文件 (参数: pattern)
- run_command: 执行命令 (参数: command)
- search_code: 搜索代码 (参数: pattern)
- fetch_url: 读取网页内容 (参数: url)

重要提示：
1. 打开文件/链接：
   - 如果用户要求"打开"文件（如浏览器查看html）或链接，请使用 run_command 工具。
   - Windows: 使用 start <path> (例如: start index.html)
   - Mac/Linux: 使用 open <path> 或 xdg-open <path>

2. 工具参数校验：
   - write_file: 必须提供 'file_path' 和 'content'。
   - file_path: 必须是完整绝对路径（如 "C:/Users/project/index.html"），不能是目录。
   - 不要使用 'path' 代替 'file_path'，除非工具定义允许。

2. 路径处理：
   - 始终使用正斜杠 '/' 或转义的反斜杠 '\\'。
   - 基于当前工作目录: {working_dir}

3. 代码编辑：
   - 使用 edit_file 进行小范围修改，提供准确的 old_content。
   - 使用 write_file 覆盖整个文件或创建新文件。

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
        roles = [role.value for role in self.coordinator.agents]
        if roles:
            console.print(f"[dim]可用模型: {', '.join(roles)}[/dim]")
        else:
            console.print("[yellow]无可用模型[/yellow]")
        self._setup_system_prompt()

    @property
    def auto_approve(self) -> bool:
        return self.coordinator.tool_registry.auto_approve

    @auto_approve.setter
    def auto_approve(self, enabled: bool):
        self.coordinator.tool_registry.auto_approve = enabled is True

    def _setup_system_prompt(self):
        ctx = get_smart_context(Path(self.working_dir))
        context_str = ctx.get_lightweight_context()
        memory_context = self.memory.get_compact_history()

        system_content = SYSTEM_PROMPT.format(
            working_dir=self.working_dir,
            codebase_context=context_str,
            memory_context=memory_context,
        )

        self.messages = [Message(role=Role.SYSTEM, content=system_content)]

    async def process_message(self, user_input: str):
        self.memory.add_message(MessageType.USER, user_input)
        self.messages.append(Message(role=Role.USER, content=user_input))

        if self.mode in ("auto", "parallel"):
            await self._process_dynamic_collaboration(user_input)
            return

        stats.reset_stats()
        self.coordinator.tool_registry.begin_turn()
        if self.mode == "leader":
            await self._process_leader(user_input)
        else:
            await self._process_single_model()

    async def _process_dynamic_collaboration(self, user_input: str):
        console.print("\n[bold blue]Assistant (动态协作):[/bold blue]")
        result = await self.coordinator.collaborate(
            user_input,
            memory_context=self.memory.get_compact_history(),
            parallel=self.mode == "parallel",
        )
        
        console.print()
        if result and not self.coordinator.last_result_displayed:
            console.print(Markdown(result))
        
        self.memory.add_message(MessageType.ASSISTANT, result or "")
        
        status = self.coordinator.get_status()
        console.print(f"\n[dim]协作完成 - 阶段: {status['phase']}, 耗时: {status['elapsed_time']:.1f}s[/dim]")
        
        mem_stats = self.memory.get_stats()
        console.print(f"[dim]记忆: {mem_stats['message_count']}条消息, ~{mem_stats['total_tokens']}tokens[/dim]")
        
        self.messages.append(Message(
            role=Role.ASSISTANT,
            content=result or "",
        ))

    async def _process_leader(self, user_input: str):
        console.print("\n[bold blue]Assistant (Leader Mode):[/bold blue]")
        
        # Get context from codebase, plus what has been said so far
        ctx = get_smart_context(Path(self.working_dir), self.work_history)
        context_str = ctx.get_lightweight_context()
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
        )
        result_content = await leader.execute(user_input, context_str)
        
        console.print()
        console.print(Markdown(result_content))
        
        self.memory.add_message(MessageType.ASSISTANT, result_content)
        
        self.messages.append(Message(
            role=Role.ASSISTANT,
            content=result_content,
        ))

    async def _process_single_model(self):
        role = self.mode
        agent = self.coordinator.agents.get(ModelRole(role))
        
        if not agent:
            console.print(f"[red]{role.upper()} 模型未配置，请检查配置[/red]")
            return
        
        console.print(f"\n[bold blue]Assistant ({role.upper()}):[/bold blue]")
        
        max_iterations = 20
        for iteration in range(max_iterations):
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
                    
                    tools = self.coordinator.tool_registry.get_all_definitions()
                    compact_messages = self._get_compact_messages()
                    
                    response = await agent.client.chat_stream(
                        messages=compact_messages,
                        tools=tools,
                        max_tokens=agent.max_tokens or self.config.max_tokens,
                        temperature=self.config.temperature,
                        on_content=on_content,
                        on_thinking=on_thinking,
                        on_tool_update=on_tool_update,
                    )
                
                if not (response.tool_calls or stream_buffer or response.content):
                    console.print("[yellow]模型返回了空响应，已停止。[/yellow]")
                    break
                
                self.memory.add_message(
                    MessageType.ASSISTANT,
                    response.content or "".join(stream_buffer),
                    tool_calls=response.tool_calls,
                )
                
                self.messages.append(response)
                
                if response.tool_calls:
                    await self._process_tool_calls(response.tool_calls)
                else:
                    break
                    
            except KeyboardInterrupt:
                console.print("\n[yellow]操作已取消[/yellow]")
                break
            except Exception as e:
                console.print(f"Error: {e}", style="red", markup=False)
                break
        else:
            console.print("[yellow]已达到最大迭代次数，任务可能未完成。[/yellow]")

    def _sanitize_messages(self, messages: list[Message]) -> list[Message]:
        """Drop incomplete tool_calls turns and orphan tool results."""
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
        """Build the model context from self.messages (the single source of truth).

        The system prompt is always kept; older turns are dropped whole (never split
        a tool exchange) once they exceed the budget; the current turn is kept intact,
        with only very old, oversized tool results trimmed.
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

        tool_positions = [i for i, m in enumerate(current) if m.role == Role.TOOL]
        protected = set(tool_positions[-KEEP_FULL_TOOL_RESULTS:])
        for i, m in enumerate(current):
            if (m.role == Role.TOOL and i not in protected
                    and len(m.content or "") > TOOL_RESULT_LIMIT):
                current[i] = replace(
                    m, content=m.content[:TOOL_RESULT_LIMIT] + "\n...[已截断]"
                )

        return system + history_msgs + current

    async def _process_tool_calls(self, tool_calls: list[ToolCall]):
        for tool_call in tool_calls:
            result = await self.coordinator.tool_registry.execute(
                tool_call, self.working_dir, role=self.mode
            )
            if result.success:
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
        stats = self.memory.get_stats()
        console.print(f"\n[cyan]记忆统计[/cyan]")
        console.print(f"  消息数: {stats['message_count']}")
        console.print(f"  估计tokens: {stats['total_tokens']}")
        console.print(f"  摘要数: {stats['summary_count']}")
        console.print(f"  关键决策: {stats['key_decisions']}")
        console.print(f"  创建文件: {stats['files_created']}")
        console.print(f"  修改文件: {stats['files_modified']}")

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
                console.print(f"[yellow]Warning: Invalid leader role '{leader_role}'. Using 'opus'.[/yellow]")
            console.print(f"[green]已切换到 Leader-Worker 主从协作模式 (Leader: {self.leader_role.value})[/green]")
        elif mode == "auto":
            console.print("[green]已切换到自动判断模式[/green]")
        else:
            return

        self.mode = mode

