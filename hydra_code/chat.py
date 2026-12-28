"""
动态多模型协作的聊天会话管理。
"""

import json
import time
from dataclasses import dataclass, field, replace
from functools import wraps
from pathlib import Path
from typing import Optional

from rich.box import ROUNDED
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import stats
from .clients import Message, Role, ToolCall, ToolDefinition
from .config import Config, VALID_ROLES
from .reasoning import (
    REASONING_LEVEL_LABELS,
    STANDARD_REASONING_LEVELS,
    get_reasoning_level_label,
    normalize_reasoning_effort,
    use_reasoning_effort_override,
)
from .codebase import WorkHistory, expand_at_mentions, get_smart_context, load_project_instructions
from .memory import ConversationMemory, MessageType, count_tokens
from .orchestration import DynamicCoordinator, LeaderCollaborator, ModelRole
from .orchestration.loop_guard import (
    LoopDetector,
    build_loop_warning_message,
    is_interactive_terminal,
    resolve_max_turns,
)
from .orchestration.utils import (
    _estimate_message_tokens,
    clip_head_tail,
    estimate_tool_tokens,
    fit_model_request,
    guard_messages_for_window,
)
from .prompts import (
    build_main_system_prompt,
    build_plan_system_prompt,
    build_verify_after_edit_nudge,
    is_code_file,
)
from . import session_store
from .tools import READ_ONLY_TOOLS
from .tools.command_tools import get_shell_syntax_rules
from .ui import console, ui

HISTORY_CHAR_BUDGET = 24000
TOOL_RESULT_LIMIT = 2000
KEEP_FULL_TOOL_RESULTS = 6
COMPACT_TRANSCRIPT_LIMIT = 32000
_MUTATING_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "delete_file",
    "move_file",
    "copy_file",
    "create_directory",
})


def _format_compact_user_text(text: str, limit: int = 3000) -> str:
    """保留短用户消息全文；超长用户消息按头尾截取并标注边界以保护末尾指令。"""
    if len(text) <= limit:
        return text
    head_len = max(1, int((limit - 60) * 0.4))
    tail_len = max(1, limit - 60 - head_len)
    omitted = len(text) - head_len - tail_len
    if omitted <= 0:
        return text
    return (
        f"[用户消息头部]\n{text[:head_len]}\n"
        f"...[中间省略 {omitted} 字符]...\n"
        f"[用户消息尾部]\n{text[-tail_len:]}"
    )


def _with_session_stats(method):
    """模型调用及其派生的异步协作者都记入当前会话。"""
    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        with self.usage.activate():
            return await method(self, *args, **kwargs)

    return wrapped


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
    usage: stats.StatsScope = field(default_factory=stats.StatsScope, init=False, repr=False)
    last_error: Optional[str] = field(init=False, default=None)
    last_save_error: Optional[str] = field(init=False, default=None)
    last_response: str = field(init=False, default="")
    loaded_instruction_files: list[str] = field(init=False, default_factory=list)
    session_id: str = field(default_factory=session_store.generate_session_id)
    max_turns: Optional[int] = None
    interactive: Optional[bool] = None
    reasoning_effort: Optional[str] = None
    role_reasoning_efforts: dict[str, str] = field(default_factory=dict)
    _turn_mutated_code_files: list[str] = field(init=False, default_factory=list)
    _turn_code_mutated_since_last_cmd: bool = field(init=False, default=False)
    _last_plan_streamed: bool = field(init=False, default=False)

    @property
    def plan_mode(self) -> bool:
        return self.coordinator.tool_registry.plan_mode

    @plan_mode.setter
    def plan_mode(self, enabled: bool) -> None:
        self.coordinator.tool_registry.plan_mode = enabled is True

    def _is_interactive(self) -> bool:
        return is_interactive_terminal() if self.interactive is None else bool(self.interactive)

    def _raw_max_turns(self) -> int:
        return self.config.max_turns if self.max_turns is None else self.max_turns

    def _effective_max_turns(self) -> Optional[int]:
        return resolve_max_turns(self._raw_max_turns(), interactive=self._is_interactive())

    def __post_init__(self):
        self.coordinator = DynamicCoordinator(
            self.config,
            self.working_dir,
            self.work_history,
            interactive=(self.interactive is not False),
        )
        self.mode = "auto"
        if self.config.single_model_mode:
            try:
                self.mode = ModelRole(self.config.default_work_mode).value
            except ValueError:
                console.print("[yellow]默认角色无效，使用 Fast 单模型模式。[/yellow]")
                self.mode = ModelRole.FAST.value
        elif self.config.default_work_mode in ("auto", "leader", "parallel"):
            self.mode = self.config.default_work_mode
        self.usage.configure_pricing(self.config.get_all_role_pricing())
        self.coordinator.apply_reasoning_overrides(
            self.reasoning_effort,
            self.role_reasoning_efforts,
        )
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

    def set_reasoning_effort(self, effort: Optional[str], *, role: Optional[str] = None) -> None:
        """设置当前会话统一思考强度或单角色覆盖（仅会话内有效，不修改全局配置）。"""
        norm_effort = normalize_reasoning_effort(effort, strict=True)
        if role is None:
            self.reasoning_effort = norm_effort
        else:
            role_key = role.strip().lower()
            if role_key not in VALID_ROLES:
                raise ValueError(f"无效角色：{role}（可选：{', '.join(VALID_ROLES)}）。")
            if norm_effort is None:
                self.role_reasoning_efforts.pop(role_key, None)
            else:
                self.role_reasoning_efforts[role_key] = norm_effort
        self.coordinator.apply_reasoning_overrides(
            self.reasoning_effort,
            self.role_reasoning_efforts,
        )

    def reset_reasoning_overrides(self) -> None:
        """清空会话级统一与角色思考强度覆盖，恢复配置默认。"""
        self.reasoning_effort = None
        self.role_reasoning_efforts.clear()
        self.coordinator.apply_reasoning_overrides(None, {})

    def get_reasoning_state(self) -> dict[str, object]:
        roles_state = {
            role: self.config.resolve_role_reasoning_state(
                role,
                session_effort=self.reasoning_effort,
                session_role_efforts=self.role_reasoning_efforts,
            )
            for role in VALID_ROLES
        }
        return {
            "global_default": normalize_reasoning_effort(self.config.default_reasoning_effort),
            "session_effort": self.reasoning_effort,
            "role_overrides": dict(self.role_reasoning_efforts),
            "roles": roles_state,
            "standard_levels": list(STANDARD_REASONING_LEVELS),
            "level_labels": dict(REASONING_LEVEL_LABELS),
            "custom_levels": self.config.get_all_custom_reasoning_levels(),
        }

    def get_reasoning_prompt_tag(self) -> str:
        if self.role_reasoning_efforts:
            return f"思考:按角色({len(self.role_reasoning_efforts)})"
        if self.reasoning_effort:
            return f"思考:{get_reasoning_level_label(self.reasoning_effort)}"
        return ""

    @property
    def permission_mode(self) -> str:
        return self.coordinator.tool_registry.permission_mode

    @permission_mode.setter
    def permission_mode(self, mode: str) -> None:
        self.coordinator.tool_registry.permission_mode = mode

    async def aclose(self) -> None:
        """关闭会话持有的底层模型客户端资源。"""
        await self.coordinator.aclose()

    def save_to_store(self) -> Optional[Path]:
        """将当前会话保存到本地存储（尚无用户消息时跳过，失败时记录并提示）。"""
        self.last_save_error = None
        non_system = [m for m in self.messages if m.role != Role.SYSTEM]
        if not non_system:
            return None
        with self.usage.activate():
            usage_snapshot = stats.snapshot_session_stats()
        payload = {
            "working_dir": str(Path(self.working_dir).resolve()),
            "mode": self.mode,
            "leader_role": self.leader_role.value,
            "reasoning_effort": self.reasoning_effort,
            "role_reasoning_efforts": dict(self.role_reasoning_efforts),
            "messages": [session_store.serialize_message(m) for m in non_system],
            "work_history": session_store.serialize_work_history(self.work_history),
            "memory": session_store.serialize_memory(self.memory),
            "stats": usage_snapshot,
        }
        try:
            return session_store.save_session(self.session_id, payload)
        except OSError as exc:
            self.last_save_error = str(exc)
            console.print(
                f"警告：会话保存失败（不影响本轮结果）：{exc}",
                style="yellow",
                markup=False,
            )
            return None

    def load_from_store(self, ref: str = "", *, include_all: bool = False) -> tuple[bool, str]:
        """从本地存储原子恢复历史会话状态（默认严格限定当前工作目录）。"""
        data = session_store.load_session(
            ref, working_dir=self.working_dir, include_all=include_all
        )
        if data is None:
            if include_all:
                return False, "未找到匹配的历史会话。"
            return False, "当前工作目录下未找到匹配的历史会话（如需跨目录恢复请使用 /resume --all）。"

        try:
            loaded_session_id = str(data.get("session_id") or session_store.generate_session_id())
            stored_dir = str(data.get("working_dir") or "").strip()
            cross_dir = bool(stored_dir) and not session_store.is_same_working_dir(stored_dir, self.working_dir)
            new_session_id = session_store.generate_session_id() if cross_dir else loaded_session_id
            new_work_history = session_store.deserialize_work_history(data.get("work_history"))
            new_memory = session_store.deserialize_memory(data.get("memory"))
            loaded_mode = str(data.get("mode") or self.mode).lower()
            new_mode = (
                loaded_mode
                if loaded_mode in ("fast", "pro", "sonnet", "opus", "auto", "leader", "parallel")
                else self.mode
            )
            try:
                new_leader_role = ModelRole(str(data.get("leader_role") or "opus").lower())
            except ValueError:
                new_leader_role = ModelRole.OPUS

            raw_reasoning = data.get("reasoning_effort")
            if raw_reasoning is not None and not isinstance(raw_reasoning, str):
                raise TypeError("reasoning_effort must be a string or null")
            new_reasoning_effort = normalize_reasoning_effort(raw_reasoning)

            raw_role_reasoning = data.get("role_reasoning_efforts")
            if raw_role_reasoning is not None and not isinstance(raw_role_reasoning, dict):
                raise TypeError("role_reasoning_efforts must be an object")
            new_role_reasoning_efforts: dict[str, str] = {}
            for r_key, r_val in (raw_role_reasoning or {}).items():
                if not isinstance(r_key, str) or not isinstance(r_val, str):
                    raise TypeError("role_reasoning_efforts entries must be strings")
                role_norm = r_key.lower()
                if role_norm in VALID_ROLES:
                    eff_norm = normalize_reasoning_effort(r_val)
                    if eff_norm is not None:
                        new_role_reasoning_efforts[role_norm] = eff_norm

            raw_messages = data.get("messages")
            if raw_messages is not None and not isinstance(raw_messages, list):
                raise TypeError("messages must be a list")
            restored_messages: list[Message] = []
            for raw_msg in raw_messages or []:
                if isinstance(raw_msg, dict):
                    try:
                        msg = session_store.deserialize_message(raw_msg)
                        if msg.role != Role.SYSTEM:
                            restored_messages.append(msg)
                    except ValueError:
                        continue
        except (ValueError, TypeError, KeyError):
            return False, "会话文件已损坏，无法恢复（当前会话状态未变更）。"

        self.session_id = new_session_id
        self.work_history = new_work_history
        self.memory = new_memory
        self.mode = new_mode
        self.leader_role = new_leader_role
        self.reasoning_effort = new_reasoning_effort
        self.role_reasoning_efforts = new_role_reasoning_efforts
        self.coordinator.reset_context(self.work_history)
        self.coordinator.apply_reasoning_overrides(
            self.reasoning_effort,
            self.role_reasoning_efforts,
        )
        self._setup_system_prompt()
        self.messages.extend(restored_messages)
        with self.usage.activate():
            stats.restore_session_stats(data.get("stats"))
        self.last_response = ""
        self.last_error = None
        self.last_save_error = None
        count = sum(1 for m in self.messages if m.role != Role.SYSTEM)
        if cross_dir:
            return (
                True,
                f"已从跨目录会话 {loaded_session_id}（原目录：{stored_dir}）在当前目录创建副本 {self.session_id}（{count} 条消息，模式：{self.mode}），原会话保持不变。",
            )
        return True, f"已恢复会话 {self.session_id}（{count} 条消息，模式：{self.mode}）。"

    def _setup_system_prompt(self):
        ctx = get_smart_context(Path(self.working_dir))
        context_str = ctx.get_lightweight_context()
        instructions, loaded_files = load_project_instructions(Path(self.working_dir))
        self.loaded_instruction_files = loaded_files
        memory_context = self.memory.get_compact_history()

        system_content = build_main_system_prompt(
            self.working_dir,
            get_shell_syntax_rules(),
            project_instructions=instructions,
            codebase_context=context_str,
            memory_context=memory_context,
        )

        self.messages = [Message(role=Role.SYSTEM, content=system_content)]

    def _mark_attached_files_read(self, attached: list[tuple[str, str]]) -> None:
        for rel, meta in attached:
            if not rel or rel.endswith("/") or meta in ("跳过二进制", "超出预算"):
                continue
            self.coordinator.tool_registry.mark_file_read(rel, self.working_dir)

    @_with_session_stats
    async def process_message(self, user_input: str):
        self.last_error = None
        self.last_response = ""
        expanded_input, attached = expand_at_mentions(user_input, self.working_dir)
        if attached:
            self._mark_attached_files_read(attached)
            summary = ", ".join(f"{path} ({meta})" for path, meta in attached)
            console.print(Text(f"- 已附加上下文: {summary}", style="dim"))

        self.memory.add_message(MessageType.USER, user_input)
        self.messages.append(Message(role=Role.USER, content=expanded_input))

        registry = self.coordinator.tool_registry
        succeeded = False
        try:
            if self.plan_mode:
                stats.reset_stats()
                registry.begin_turn(user_input[:60])
                await self._process_plan(expanded_input)
            elif self.mode in ("auto", "parallel"):
                await self._process_dynamic_collaboration(expanded_input)
            else:
                stats.reset_stats()
                registry.begin_turn(user_input[:60])
                if self.mode == "leader":
                    await self._process_leader(expanded_input)
                else:
                    await self._process_single_model()
            succeeded = self.last_error is None
        finally:
            registry.finalize_todo(succeeded=succeeded)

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

        self.last_response = result or ""
        self.last_error = self.coordinator.last_error
        console.print()
        if result and not self.coordinator.last_result_displayed:
            console.print(Markdown(result))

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
        self.last_response = result_content or ""
        self.last_error = leader.last_error

        console.print()
        console.print(Markdown(result_content))
        ui.print_turn_footer(time.time() - started_at, stats.get_stats())

        self.memory.add_message(MessageType.ASSISTANT, result_content)

        self.messages.append(Message(
            role=Role.ASSISTANT,
            content=result_content,
        ))

    def _select_plan_agent(self):
        if self.mode in ("fast", "pro", "sonnet", "opus"):
            agent = self.coordinator.agents.get(ModelRole(self.mode))
            if agent is not None:
                return agent
        for role in (ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO, ModelRole.FAST):
            agent = self.coordinator.agents.get(role)
            if agent is not None:
                return agent
        return None

    @_with_session_stats
    async def generate_plan(
        self,
        task_text: str,
        *,
        revision_feedback: str = "",
        previous_plan: str = "",
        expand_mentions: bool = True,
    ) -> str:
        """在临时只读规划门禁下调研工作区并生成结构化中文执行方案。"""
        self.last_error = None
        self.last_response = ""
        self._last_plan_streamed = False
        agent = self._select_plan_agent()
        if agent is None:
            self.last_error = "没有可用于规划的模型，请检查配置。"
            return f"错误：{self.last_error}"

        if expand_mentions:
            expanded_task, attached = expand_at_mentions(task_text, self.working_dir)
            if attached:
                self._mark_attached_files_read(attached)
        else:
            expanded_task = task_text
        ctx = get_smart_context(Path(self.working_dir), self.work_history)
        context_str = ctx.get_lightweight_context()
        instructions, loaded_files = load_project_instructions(Path(self.working_dir))
        self.loaded_instruction_files = loaded_files
        if instructions:
            context_str += "\n\n" + instructions
        memory_context = self.memory.get_compact_history()
        if memory_context:
            context_str += "\n\n## 对话记忆\n" + memory_context

        plan_system = build_plan_system_prompt(
            self.working_dir,
            get_shell_syntax_rules(),
            context_str,
        )

        user_prompt = expanded_task
        if previous_plan and revision_feedback:
            user_prompt = (
                f"原始需求：{expanded_task}\n\n"
                f"上一版方案：\n{previous_plan}\n\n"
                f"请根据以下修改意见修订方案（仍保持只读调研）：\n{revision_feedback}"
            )

        messages: list[Message] = [
            Message(role=Role.SYSTEM, content=plan_system),
            Message(role=Role.USER, content=user_prompt),
        ]

        ask_user_tool = ToolDefinition(
            name="ask_user",
            description="Ask the user to clarify critical ambiguities before finalizing the plan.",
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Concise clarification question."},
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional recommended choices.",
                    },
                    "default_assumption": {
                        "type": "string",
                        "description": "Default assumption if the user presses Enter.",
                    },
                },
                "required": ["question"],
            },
        )

        registry = self.coordinator.tool_registry
        interactive = self._is_interactive()
        max_limit = resolve_max_turns(self._raw_max_turns(), interactive=interactive)
        loop_detector = LoopDetector()
        pending_nudge: Optional[str] = None
        step = 0
        succeeded = False

        previous_mode = registry.permission_mode
        registry.plan_mode = True
        try:
            registry.reset_todo()
            while max_limit is None or step < max_limit:
                step += 1
                tools = registry.get_all_definitions() + [ask_user_tool]
                req_messages = (
                    list(messages) + [Message(role=Role.USER, content=pending_nudge)]
                    if pending_nudge
                    else messages
                )
                pending_nudge = None

                plan_stream_buf: list[str] = []
                try:
                    req_messages, max_tokens = fit_model_request(
                        req_messages, tools, self.config.get_role_context_window(agent.role.value),
                        agent.max_tokens or self.config.max_tokens,
                    )
                    stats.record_call(role=agent.role.value)
                    with ui.create_live_session() as session:
                        def _on_plan_content(chunk: str) -> None:
                            plan_stream_buf.append(chunk)
                            session.update_content(chunk)

                        response = await agent.client.chat_stream(
                            messages=req_messages,
                            tools=tools,
                            max_tokens=max_tokens,
                            temperature=self.config.temperature,
                            on_content=_on_plan_content,
                            on_thinking=session.update_thinking,
                            on_tool_update=session.update_tool,
                        )
                    stats.record_usage(agent.role.value, getattr(response, "usage", None))
                except Exception as exc:
                    self.last_error = str(exc) or type(exc).__name__
                    return f"错误：规划调用失败（{self.last_error}）"

                if not response.tool_calls:
                    if not (response.content or "").strip():
                        self.last_error = "未生成有效方案。"
                        return f"错误：{self.last_error}"
                    succeeded = True
                    self._last_plan_streamed = bool(plan_stream_buf)
                    self.last_response = response.content
                    return response.content

                messages.append(response)
                asked_user = False
                any_succeeded = False
                pending_ro: list[ToolCall] = []

                async def _flush_ro() -> None:
                    nonlocal any_succeeded
                    if not pending_ro:
                        return
                    batch_results = await registry.execute_batch(
                        pending_ro, self.working_dir, role=agent.role.value
                    )
                    for ro_tc, ro_res in zip(pending_ro, batch_results):
                        if ro_res.success:
                            any_succeeded = True
                        messages.append(ro_res.to_message(ro_tc.id))
                    pending_ro.clear()

                for tc in response.tool_calls:
                    args = tc.arguments if isinstance(tc.arguments, dict) else {}
                    if tc.name == "ask_user":
                        await _flush_ro()
                        question = str(args.get("question") or "").strip()
                        if not question:
                            messages.append(Message(Role.TOOL, "Error: question is required.", tool_call_id=tc.id))
                            continue
                        raw_options = args.get("options")
                        options = (
                            [str(o).strip() for o in raw_options if o is not None and str(o).strip()]
                            if isinstance(raw_options, list)
                            else []
                        )
                        default_assumption = str(args.get("default_assumption") or "").strip()
                        if not interactive:
                            answer = (
                                f"当前为非交互模式，请按默认方案规划：{default_assumption}"
                                if default_assumption
                                else "当前为非交互模式，请按最合理的默认方案规划。"
                            )
                        else:
                            answer = await ui.ask_user(
                                agent.role.value,
                                question,
                                options=options or None,
                                default_assumption=default_assumption,
                            )
                            asked_user = True
                        any_succeeded = True
                        messages.append(Message(Role.TOOL, f"用户回复：{answer}", tool_call_id=tc.id))
                    elif tc.name not in READ_ONLY_TOOLS:
                        await _flush_ro()
                        messages.append(Message(
                            Role.TOOL,
                            f"Error: 当前处于只读规划模式 (/plan)，禁止执行 '{tc.name}'。",
                            tool_call_id=tc.id,
                        ))
                    else:
                        pending_ro.append(tc)

                await _flush_ro()

                if asked_user:
                    loop_detector.reset_after_user_guidance()
                else:
                    action, reason = loop_detector.record_turn(
                        response.tool_calls,
                        any_succeeded=any_succeeded,
                        any_mutated=False,
                    )
                    if action == "warn":
                        pending_nudge = build_loop_warning_message(reason, allow_ask_user=True)
                    elif action == "halt":
                        self.last_error = f"规划时检测到循环或停滞：{reason}"
                        return f"错误：{self.last_error}"
            self.last_error = f"规划已达到最大轮数 ({max_limit})，未生成完整方案。"
            return f"错误：{self.last_error}"
        finally:
            # 规划期间若用户已主动切换权限，保留最新选择。
            if registry.plan_mode:
                registry.permission_mode = previous_mode
            registry.finalize_todo(succeeded=succeeded)

    async def _process_plan(self, task_text: str) -> str:
        ui.print_turn_header("只读规划模式 (/plan)")
        started_at = time.time()
        plan_text = await self.generate_plan(task_text, expand_mentions=False)
        console.print()
        if plan_text and not self._last_plan_streamed:
            console.print(Markdown(plan_text))
        ui.print_turn_footer(time.time() - started_at, stats.get_stats(), extra="只读规划")
        self.memory.add_message(MessageType.ASSISTANT, plan_text)
        self.messages.append(Message(role=Role.ASSISTANT, content=plan_text))
        return plan_text

    def _build_local_compaction_summary(self, non_sys: list[Message], focus: str = "") -> str:
        user_reqs = [
            clip_head_tail((m.content or "").strip().replace("\n", " "), 240, head_ratio=0.4)
            for m in non_sys
            if m.role == Role.USER and (m.content or "").strip()
        ]
        last_assistant = next(
            (
                clip_head_tail((m.content or "").strip(), 400, head_ratio=0.4)
                for m in reversed(non_sys)
                if m.role == Role.ASSISTANT and (m.content or "").strip()
            ),
            "（无）",
        )
        lines = ["### 任务目标与近期请求"]
        if user_reqs:
            for req in user_reqs[-5:]:
                lines.append(f"- {req}")
        else:
            lines.append("- （无明确用户请求记录）")
        if focus:
            lines.append(f"- 保留重点：{focus}")
        files_summary = self.work_history.get_summary().strip()
        if files_summary:
            lines.append("\n### 已变更文件")
            lines.append(files_summary)
        if self.memory.key_decisions:
            lines.append("\n### 关键决策")
            for dec in self.memory.key_decisions[-6:]:
                lines.append(f"- {dec.content[:140]}")
        lines.append("\n### 最近进展")
        lines.append(last_assistant)
        return "\n".join(lines)

    @_with_session_stats
    async def compact_conversation(self, focus: str = "") -> tuple[bool, str]:
        """优先调用最经济的模型对历史对话执行结构化中文语义压缩。"""
        non_sys = [m for m in self.messages if m.role != Role.SYSTEM]
        if len(non_sys) < 2:
            return False, "当前对话内容较少，无需压缩。"

        before_chars = sum(self._message_size(m) for m in non_sys)
        formatted: list[str] = []
        for msg in non_sys:
            if msg.role == Role.TOOL:
                body = clip_head_tail(msg.content or "", 600, head_ratio=0.4)
                line = f"[工具结果] {body}"
            elif msg.role == Role.ASSISTANT:
                parts: list[str] = []
                if msg.content and msg.content.strip():
                    parts.append(clip_head_tail(msg.content.strip(), 2000, head_ratio=0.4))
                if msg.tool_calls:
                    names = ", ".join(tc.name for tc in msg.tool_calls)
                    parts.append(f"(调用工具: {names})")
                line = "[助手] " + " ".join(parts)
            else:
                line = f"[用户] {_format_compact_user_text((msg.content or '').strip(), limit=3000)}"
            formatted.append(line)

        if sum(len(line) + 1 for line in formatted) <= COMPACT_TRANSCRIPT_LIMIT:
            transcript_parts = formatted
        else:
            # 超限时保留头部初始目标与尾部最新窗口，防止最新指令被截断
            head_budget = min(6000, COMPACT_TRANSCRIPT_LIMIT // 5)
            head_parts: list[str] = []
            head_used = 0
            for line in formatted:
                cost = len(line) + 1
                if head_used + cost > head_budget:
                    break
                head_parts.append(line)
                head_used += cost
            head_count = len(head_parts)

            tail_budget = COMPACT_TRANSCRIPT_LIMIT - head_used - 200
            if tail_budget < 0:
                tail_budget = COMPACT_TRANSCRIPT_LIMIT // 2
            tail_rev: list[str] = []
            tail_used = 0
            tail_start = len(formatted)
            for idx in range(len(formatted) - 1, head_count - 1, -1):
                line = formatted[idx]
                cost = len(line) + 1
                if tail_used + cost > tail_budget:
                    break
                tail_rev.append(line)
                tail_used += cost
                tail_start = idx
            if not tail_rev and head_count < len(formatted):
                tail_rev.append(clip_head_tail(formatted[-1], max(200, tail_budget), head_ratio=0.4))
                tail_start = len(formatted) - 1

            omitted = max(0, tail_start - head_count)
            transcript_parts = list(head_parts)
            if omitted > 0:
                transcript_parts.append(f"...[中间 {omitted} 条较早记录已略过]...")
            transcript_parts.append("[以下为近期及最新对话，请务必完整保留其中的最新指令、决策与待办]")
            transcript_parts.extend(reversed(tail_rev))

        transcript = "\n".join(transcript_parts)
        focus_hint = f"\n重点保留以下信息：{focus}" if focus.strip() else ""
        compact_prompt = (
            "请将以下编程助手历史对话压缩为简洁、准确、结构化的中文工作摘要，"
            "必须保留：1) 任务目标与约束；2) 已创建/修改的文件及关键变更；"
            "3) 已确定的设计决策；4) 当前进展、失败教训与待办事项。"
            "禁止编造未发生的修改。"
            f"{focus_hint}\n\n对话记录：\n{transcript}"
        )

        # 按最经济梯队优先选择压缩模型
        agent = None
        for role in (ModelRole.FAST, ModelRole.PRO, ModelRole.SONNET, ModelRole.OPUS):
            candidate = self.coordinator.agents.get(role)
            if candidate is not None:
                agent = candidate
                break

        summary = ""
        used_label = "本地规则"
        if agent is not None:
            try:
                request, max_tokens = fit_model_request(
                    [
                        Message(role=Role.SYSTEM, content="你是精炼的技术会话压缩助手，只输出结构化中文摘要。"),
                        Message(role=Role.USER, content=compact_prompt),
                    ],
                    [], self.config.get_role_context_window(agent.role.value),
                    min(agent.max_tokens or self.config.max_tokens, 2048),
                )
                stats.record_call(role=agent.role.value)
                with use_reasoning_effort_override("off"):
                    response = await agent.client.chat_stream(
                        messages=request,
                        tools=[],
                        max_tokens=max_tokens,
                        temperature=0.0,
                    )
                stats.record_usage(agent.role.value, getattr(response, "usage", None))
                if response.content and response.content.strip():
                    summary = response.content.strip()
                    used_label = f"{agent.role.value} 模型"
            except Exception:
                summary = ""

        if not summary:
            summary = self._build_local_compaction_summary(non_sys, focus=focus.strip())

        if not self.messages or self.messages[0].role != Role.SYSTEM:
            self._setup_system_prompt()
        system_msg = self.messages[0]
        self.messages = [
            system_msg,
            Message(role=Role.USER, content=f"[历史对话已压缩摘要]\n{summary}"),
            Message(role=Role.ASSISTANT, content="已了解上述历史上下文与关键决策，请继续指示。"),
        ]
        self.memory.summaries.append(summary)
        self.memory.messages.clear()
        return True, f"已使用 {used_label} 压缩 {len(non_sys)} 条消息（{before_chars} 字 -> {len(summary)} 字）。"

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
        transient_messages: Optional[list[Message]] = None
        wrapping_up = False
        hit_limit = False
        step = 0
        had_successful_tool = False
        last_reply_text = ""
        self._turn_mutated_code_files: list[str] = []
        self._turn_code_mutated_since_last_cmd = False
        verification_nudged = False

        while max_turns is None or step < max_turns or wrapping_up:
            step += 1
            stream_buffer: list[str] = []

            try:
                with ui.create_live_session() as session:
                    def on_thinking(chunk: str):
                        session.update_thinking(chunk)

                    def on_content(chunk: str):
                        stream_buffer.append(chunk)
                        session.update_content(chunk)

                    def on_tool_update(tool_name: str, args_chunk: str):
                        session.update_tool(tool_name, args_chunk)

                    tools = [] if wrapping_up else self.coordinator.tool_registry.get_all_definitions()
                    window = self.config.get_role_context_window(role)
                    tool_tokens = estimate_tool_tokens(tools)
                    request_messages = self._get_compact_messages(
                        pending_nudge=pending_nudge,
                        transient_messages=transient_messages,
                        tool_tokens=tool_tokens,
                    )
                    pending_nudge = None
                    transient_messages = None
                    # 当前轮和系统提示必须保留。必要时缩小输出上限，避免发送超窗请求。
                    remaining = window - tool_tokens - sum(self._message_tokens(m) for m in request_messages)
                    if remaining <= 0:
                        raise ValueError(
                            f"本轮输入估计已达到模型上下文窗口（{window} tokens），请缩短输入或减少附件。"
                        )

                    stats.record_call(role=role)
                    response = await agent.client.chat_stream(
                        messages=request_messages,
                        tools=tools,
                        max_tokens=min(agent.max_tokens or self.config.max_tokens, remaining),
                        temperature=self.config.temperature,
                        on_content=on_content,
                        on_thinking=on_thinking,
                        on_tool_update=on_tool_update,
                    )
                stats.record_usage(role, getattr(response, "usage", None))

                reply_text = response.content or "".join(stream_buffer)
                if not (response.tool_calls or reply_text.strip()):
                    if not had_successful_tool and not last_reply_text:
                        self.last_error = "模型返回了空响应，已停止。"
                        console.print("[yellow]模型返回了空响应，已停止。[/yellow]")
                    break

                if reply_text.strip():
                    last_reply_text = reply_text
                    self.last_response = reply_text

                should_verify_nudge = (
                    not wrapping_up
                    and not response.tool_calls
                    and reply_text.strip()
                    and self.config.verify_after_edit
                    and not verification_nudged
                    and self._turn_code_mutated_since_last_cmd
                    and not self.plan_mode
                    and (max_turns is None or step < max_turns)
                )
                if should_verify_nudge:
                    verification_nudged = True
                    # 过早收尾文本仅作为瞬时上下文发给下一轮，避免历史出现连续 ASSISTANT 消息
                    transient_messages = [
                        response,
                        Message(
                            role=Role.USER,
                            content=build_verify_after_edit_nudge(self._turn_mutated_code_files),
                        ),
                    ]
                    continue

                self.memory.add_message(
                    MessageType.ASSISTANT,
                    reply_text,
                    tool_calls=response.tool_calls,
                )
                self.messages.append(response)

                if wrapping_up or not response.tool_calls:
                    break

                any_succeeded, any_mutated = await self._process_tool_calls(response.tool_calls)
                if any_succeeded:
                    had_successful_tool = True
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
                            self.last_error = f"检测到循环或停滞（{reason}），用户已中止任务。"
                            console.print("[yellow]已中止当前任务。[/yellow]")
                            break
                    else:
                        self.last_error = f"检测到循环或停滞：{reason}"
                        console.print(f"[yellow]检测到循环或停滞（{reason}），已自动停止。[/yellow]")
                        break

            except KeyboardInterrupt:
                self.last_error = "操作已取消"
                console.print("\n[yellow]操作已取消[/yellow]")
                break
            except Exception as e:
                self.last_error = str(e)
                console.print(f"错误：{e}", style="red", markup=False)
                break
        else:
            hit_limit = True

        if hit_limit and max_turns is not None:
            self.last_error = f"已达到最大轮数 ({max_turns})，任务可能未完成。"
            console.print(f"[yellow]{self.last_error}[/yellow]")
        if last_reply_text and not self.last_response:
            self.last_response = last_reply_text
        non_sys = [m for m in self.messages if m.role != Role.SYSTEM]
        non_sys_tokens = sum(self._message_tokens(m) for m in non_sys)
        budget = self._get_history_token_budget(role)
        footer_extra = ""
        if budget > 0 and non_sys_tokens >= int(budget * 0.8):
            if self.config.auto_compact and interactive and len(non_sys) >= 4:
                ok_compact, _ = await self.compact_conversation()
                footer_extra = "上下文接近阈值，已自动压缩" if ok_compact else "上下文较长，可 /compact 压缩"
            else:
                footer_extra = f"上下文较长（约 {non_sys_tokens}/{budget} tokens），可 /compact 压缩"
        ui.print_turn_footer(time.time() - started_at, stats.get_stats(), extra=footer_extra)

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

    _message_tokens = staticmethod(_estimate_message_tokens)

    def _get_history_token_budget(self, role: Optional[str] = None, *, tool_tokens: int = 0) -> int:
        active_role = role or (self.mode if self.mode in ("fast", "pro", "sonnet", "opus") else self.leader_role.value)
        window = self.config.get_role_context_window(active_role)
        _, _, _, _, role_max_tokens = self.config.get_role_config(active_role)
        reserve_output = role_max_tokens or self.config.max_tokens
        sys_tokens = (
            self._message_tokens(self.messages[0])
            if (self.messages and self.messages[0].role == Role.SYSTEM)
            else 0
        )
        usable = max(0, window - reserve_output - sys_tokens)
        # 工具说明与原有的协议余量共用一份预算。
        return max(0, min(int(usable * 0.75), usable - tool_tokens))

    def _get_compact_messages(
        self,
        *,
        pending_nudge: Optional[str] = None,
        transient_messages: Optional[list[Message]] = None,
        tool_tokens: int = 0,
    ) -> list[Message]:
        """以 self.messages 为唯一来源按当前模型 Token 预算构建上下文。

        始终保留系统提示词；历史超出 Token 预算时按整轮丢弃（绝不拆分工具调用配对）；
        保留当前任务和工具配对，必要时缩短工具结果。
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

        # 瞬时提示参与预算计算，但不写入历史，也不改变当前轮的边界。
        if transient_messages:
            current.extend(transient_messages)
        if pending_nudge:
            current.append(Message(role=Role.USER, content=pending_nudge))
        tool_positions = [i for i, m in enumerate(current) if m.role == Role.TOOL]
        for i in tool_positions[:-KEEP_FULL_TOOL_RESULTS]:
            content = current[i].content or ""
            if len(content) > TOOL_RESULT_LIMIT:
                current[i] = replace(current[i], content=content[:TOOL_RESULT_LIMIT] + "\n...[已截断]")

        turns: list[list[Message]] = []
        for m in history:
            if m.role == Role.USER or not turns:
                turns.append([m])
            else:
                turns[-1].append(m)

        budget = self._get_history_token_budget(tool_tokens=tool_tokens)
        kept: list[list[Message]] = []
        used = sum(self._message_tokens(m) for m in current)
        for turn in reversed(turns):
            turn = [replace(m, reasoning_content=None) for m in turn]
            size = sum(self._message_tokens(m) for m in turn)
            if used + size > budget:
                break
            kept.append(turn)
            used += size
        history_msgs = [m for turn in reversed(kept) for m in turn]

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
                if used + count_tokens(summary_block) <= budget:
                    system = [replace(system[0], content=(system[0].content or "") + summary_block)]

        prepared = system + history_msgs + current
        if tool_positions:
            return guard_messages_for_window(
                prepared, self.config.get_role_context_window(self.mode),
                task_index=len(system) + len(history_msgs), tool_tokens=tool_tokens,
            )
        return prepared

    async def _process_tool_calls(self, tool_calls: list[ToolCall]) -> tuple[bool, bool]:
        from .orchestration.utils import did_command_actually_run

        any_succeeded = False
        any_mutated = False
        results = await self.coordinator.tool_registry.execute_batch(
            tool_calls, self.working_dir, role=self.mode
        )
        for tool_call, result in zip(tool_calls, results):
            if tool_call.name == "run_command" and did_command_actually_run(tool_call, result):
                self._turn_code_mutated_since_last_cmd = False
            if result.success:
                any_succeeded = True
                if tool_call.name in _MUTATING_TOOLS:
                    any_mutated = True
                args = tool_call.arguments
                path = args.get("file_path") or args.get("path") or args.get("destination", "")
                meta = result.metadata if isinstance(result.metadata, dict) else {}
                is_created = bool(meta.get("created", True))
                actual_target = str(meta.get("target_path") or path)
                if tool_call.name == "write_file":
                    if path and is_code_file(path):
                        self._turn_mutated_code_files.append(path)
                        self._turn_code_mutated_since_last_cmd = True
                    if is_created:
                        self.work_history.add_file_created(path)
                        if path and path not in self.memory.files_created:
                            self.memory.files_created.append(path)
                    else:
                        self.work_history.add_file_modified(path)
                        if path and path not in self.memory.files_modified:
                            self.memory.files_modified.append(path)
                elif tool_call.name == "edit_file":
                    if path and is_code_file(path):
                        self._turn_mutated_code_files.append(path)
                        self._turn_code_mutated_since_last_cmd = True
                    self.work_history.add_file_modified(path)
                    if path and path not in self.memory.files_modified:
                        self.memory.files_modified.append(path)
                elif tool_call.name == "delete_file":
                    self.work_history.add_file_deleted(path)
                elif tool_call.name in ("move_file", "copy_file"):
                    if actual_target and is_code_file(actual_target):
                        self._turn_mutated_code_files.append(actual_target)
                        self._turn_code_mutated_since_last_cmd = True
                    if is_created:
                        self.work_history.add_file_created(actual_target)
                    else:
                        self.work_history.add_file_modified(actual_target)
                    if tool_call.name == "move_file":
                        src = str(args.get("source") or "")
                        if src:
                            self.work_history.add_file_deleted(src)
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
        with self.usage.activate():
            stats.reset_session_stats()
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

