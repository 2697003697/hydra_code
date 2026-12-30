"""
Leader-Worker 主从协作模式。

由最强的 Leader 模型负责规划、设计决策、只读观察与结果审查，
将搜索、编辑、构建和测试委派给更经济的 Worker 模型；
在需要亲自兜底时通过 take_over 按需解锁写文件和命令执行工具。
"""

import asyncio
import json
import re
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional

from .loop_guard import (
    LoopDetector,
    build_loop_warning_message,
    is_interactive_terminal,
    resolve_max_turns,
)
from .roles import ModelRole, ROLE_PROFILES
from .utils import (
    clip_head_tail,
    clip_tool_output,
    fit_model_request,
    guard_messages_for_window,
    is_within_target_files,
    normalize_workspace_rel_path,
)
from ..config import DEFAULT_CONTEXT_WINDOW
from ..clients import Message, Role, ToolCall, ToolDefinition
from ..tools import ToolRegistry, ToolResult
from ..tools.base import READ_ONLY_TOOLS as BASE_READ_ONLY_TOOLS, is_readonly_command, tool_changed_workspace
from ..prompts import build_leader_system_prompt, build_worker_system_prompt
from ..tools.command_tools import get_shell_syntax_rules
from ..ui import emit_runtime_log, ui


MAX_WORKER_STEPS = 20
MAX_IDLE_ROUNDS = 2
MAX_TOTAL_REVISIONS = 3
SOFT_SAME_WORKER_REVISIONS = 2
WORKER_REPORT_LIMIT = 4000
LEADER_CONTEXT_GUARD_CHARS = 60000
LEADER_TOOL_TRUNCATE_AT = 3000
LEADER_TOOL_KEEP_CHARS = 2500
LEADER_KEEP_RECENT_MSGS = 6

READONLY_TOOLS = (BASE_READ_ONLY_TOOLS - {"todo_write"}) | {"fetch_url"}

META_TOOLS = frozenset({
    "delegate_task",
    "review_task",
    "take_over",
    "ask_user",
    "finish_task",
})

CONTINUE_PROMPT = (
    "请继续：需要观察时使用只读工具，存在关键需求歧义时调用 ask_user 向用户确认，"
    "需要执行时使用 delegate_task 分派任务，需要亲自修改或运行命令时先调用 take_over(reason)；"
    "如果所有工作均已完成并验收，请调用 finish_task(summary) 提交总结。"
)

_COMPLETION_LINE_RE = re.compile(
    r"(?im)^\s*(?:#+\s*|[-*]\s*|\*\*)*\s*(?:任务已完成|任务完成|task completed|task is completed)\s*(?:[!！。:：\*]|$)"
)


_WRITE_GUARD_TOOLS = frozenset({
    "write_file", "edit_file", "delete_file", "move_file", "copy_file", "create_directory",
})


@dataclass
class RunRecord:
    """Worker 单次运行期间由工具层客观采集的执行事实。"""

    steps_used: int = 0
    files_created: list[str] = field(default_factory=list)
    files_modified: list[str] = field(default_factory=list)
    files_deleted: list[str] = field(default_factory=list)
    commands: list[tuple[str, str]] = field(default_factory=list)  # (command, status)
    denied_tools: list[str] = field(default_factory=list)
    failed_tools: list[str] = field(default_factory=list)
    last_error_detail: str = ""
    hit_max_steps: bool = False
    error: str = ""

    @property
    def has_changes(self) -> bool:
        return bool(self.files_created or self.files_modified or self.files_deleted)

    @property
    def failed_commands(self) -> list[tuple[str, str]]:
        return [(cmd, status) for cmd, status in self.commands if status != "ok"]


@dataclass
class SubTask:
    id: str
    description: str
    assigned_to: ModelRole
    status: str = "pending"  # pending, assigned, completed, failed, reviewed
    result: str = ""
    feedback: str = ""
    target_files: list[str] = field(default_factory=list)
    acceptance_criteria: str = ""
    revisions: int = 0
    same_worker_revisions: int = 0
    last_raw_report: str = ""
    messages: list[Message] = field(default_factory=list)
    history: list[RunRecord] = field(default_factory=list)


@dataclass
class _PendingDelegation:
    tool_call: ToolCall
    worker_role: ModelRole
    task_desc: str
    target_files: list[str]
    acceptance_criteria: str


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "y", "1")
    return bool(value)


def _normalize_target_files(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, list):
        items = [str(item) for item in raw if item is not None]
    else:
        return []
    return [item.strip() for item in items if item.strip()]


def _norm_rel_path(path_str: str, working_dir: Optional[str | Path] = None) -> str:
    normalized = normalize_workspace_rel_path(path_str, working_dir=working_dir)
    return normalized if normalized is not None else ".."


def _paths_conflict(
    files_a: list[str],
    files_b: list[str],
    working_dir: Optional[str | Path] = None,
) -> bool:
    norm_a = [normalize_workspace_rel_path(p, working_dir=working_dir) for p in files_a]
    norm_b = [normalize_workspace_rel_path(p, working_dir=working_dir) for p in files_b]
    for a in norm_a:
        for b in norm_b:
            if a is None or b is None or a == "." or b == ".":
                return True
            if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
    return False


def _can_run_parallel(
    file_lists: list[list[str]],
    working_dir: Optional[str | Path] = None,
) -> bool:
    if len(file_lists) < 2:
        return False
    if any(not fl for fl in file_lists):
        return False
    for i in range(len(file_lists)):
        for j in range(i + 1, len(file_lists)):
            if _paths_conflict(file_lists[i], file_lists[j], working_dir=working_dir):
                return False
    return True


def _is_completion_reply(content: str) -> bool:
    if not content:
        return False
    return bool(_COMPLETION_LINE_RE.search(content))


def _append_unique(items: list[str], value: str) -> None:
    if value and value not in items:
        items.append(value)


def _format_run_ledger(record: RunRecord) -> str:
    lines = ["[客观执行账单]", f"- 步数: {record.steps_used}/{MAX_WORKER_STEPS}"]
    change_parts = []
    if record.files_created:
        change_parts.append(f"创建: {', '.join(record.files_created)}")
    if record.files_modified:
        change_parts.append(f"修改: {', '.join(record.files_modified)}")
    if record.files_deleted:
        change_parts.append(f"删除: {', '.join(record.files_deleted)}")
    if change_parts:
        lines.append(f"- 变更文件: {' | '.join(change_parts)}")
    else:
        lines.append("- 变更文件: 无（未执行写操作）")

    if record.commands:
        cmd_desc = ", ".join(f"`{cmd}` ({status})" for cmd, status in record.commands)
        lines.append(f"- 执行命令: {cmd_desc}")
    if record.denied_tools:
        lines.append(f"- 用户拒绝: {', '.join(record.denied_tools)}")
    if record.failed_tools:
        lines.append(f"- 失败工具: {', '.join(record.failed_tools)}")
    if record.last_error_detail:
        lines.append(f"- 最近失败摘要: {record.last_error_detail}")
    if record.hit_max_steps:
        lines.append("- 状态: 达到最大步数，任务可能未完成")
    elif record.error:
        lines.append(f"- 状态: 执行出错 ({record.error})")
    return "\n".join(lines)


def _detect_stagnation(prev: Optional[RunRecord], curr: RunRecord) -> Optional[str]:
    if curr.denied_tools:
        return "关键工具被用户拒绝，建议调整方案或向用户确认。"
    if curr.error:
        return f"Worker 执行报错：{curr.error}，建议升级到更强 Worker 或调用 take_over 接管。"
    if not curr.has_changes and (curr.failed_tools or curr.failed_commands):
        return "本轮未产生任何文件变更且仍有失败，建议升级到更强 Worker 或调用 take_over 接管。"
    if (
        prev is not None
        and prev.failed_commands
        and curr.failed_commands
        and prev.failed_commands == curr.failed_commands
        and not curr.has_changes
    ):
        return "命令仍以相同方式失败且无新改动，建议换更强 Worker 或调用 take_over 接管。"
    return None


def _estimate_message_chars(msg: Message) -> int:
    total = len(msg.content or "") + len(msg.reasoning_content or "")
    for tc in msg.tool_calls or []:
        try:
            total += len(json.dumps(tc.arguments, ensure_ascii=False))
        except (TypeError, ValueError, AttributeError):
            total += len(str(tc))
    return total


class LeaderCollaborator:
    """
    实现分层 Leader-Worker 协作模式。
    Leader（默认 Opus）负责规划、委派、基于客观账单审查，并可按需接管写与命令工具。
    """

    def __init__(
        self,
        agents: dict[ModelRole, Any],
        tool_registry: ToolRegistry,
        working_dir: str,
        leader_role: ModelRole = ModelRole.OPUS,
        max_tokens: int = 4096,
        temperature: float = 0.0,
        work_history: Any = None,
        memory: Any = None,
        max_steps: Optional[int] = None,
        interactive: Optional[bool] = None,
    ):
        self.agents = agents
        self.tool_registry = tool_registry
        self.working_dir = working_dir
        self.leader_role = leader_role
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.work_history = work_history
        self.memory = memory
        self.workers = self._compute_workers()
        self.tasks: dict[str, SubTask] = {}
        self.interactive = is_interactive_terminal() if interactive is None else bool(interactive)
        self.max_steps: Optional[int] = resolve_max_turns(max_steps or 0, interactive=self.interactive)
        self.user_request = ""
        self.context = ""
        self._taken_over = False
        self._take_over_reason = ""
        self._shared_changes: list[str] = []
        self._mutation_count: int = 0
        self.last_error: Optional[str] = None

    def _compute_workers(self) -> dict[ModelRole, Any]:
        return {r: a for r, a in self.agents.items() if r != self.leader_role}

    def _pick_leader(self):
        leader_agent = self.agents.get(self.leader_role)
        if leader_agent:
            return leader_agent
        if not self.agents:
            return None
        # 回退顺序：Opus -> Sonnet -> Pro -> Fast -> 任意可用角色
        for role in [ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO, ModelRole.FAST]:
            if role in self.agents:
                self.leader_role = role
                break
        else:
            self.leader_role = next(iter(self.agents.keys()))
        ui.print_phase("Leader 模式", f"已回退至 Leader（{self.leader_role.value}）")
        return self.agents[self.leader_role]

    def _format_workers_profile(self) -> str:
        if not self.workers:
            return "无（请自行完成全部工作）"
        lines = []
        for role, agent in self.workers.items():
            model_name = getattr(agent, "model_name", role.value)
            profile = ROLE_PROFILES.get(role, "通用执行")
            desc = getattr(agent, "description", "") or ""
            detail = f"{profile}；{desc}" if desc else profile
            lines.append(f"- {role.value} ({model_name}): {detail}")
        return "\n".join(lines)

    def _build_leader_tools(self, *, wrap_up_only: bool = False) -> list[ToolDefinition]:
        finish_tool = ToolDefinition(
            name="finish_task",
            description="Submit the final summary and complete the task once all work is verified.",
            parameters={
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "Final summary of completed work, key changes, and verification results.",
                    }
                },
                "required": ["summary"],
            },
        )
        if wrap_up_only:
            return [finish_tool]

        all_tools = [
            t for t in self.tool_registry.get_all_definitions() if t.name != "todo_write"
        ]
        if not self.workers or self._taken_over:
            tools = list(all_tools)
        else:
            tools = [t for t in all_tools if t.name in READONLY_TOOLS]

        ask_user_tool = ToolDefinition(
            name="ask_user",
            description=(
                "Ask the user to clarify critical ambiguities that cannot be resolved via read-only inspection. "
                "Do NOT ask things you can check yourself; batch key questions together and provide a sensible default_assumption."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "Concise clarification question (combine closely related questions into one prompt).",
                    },
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of recommended choices for quick selection.",
                    },
                    "default_assumption": {
                        "type": "string",
                        "description": "Recommended default assumption if the user presses Enter or runs non-interactively.",
                    },
                },
                "required": ["question"],
            },
        )

        if self.tool_registry.plan_mode:
            from ..tools.base import READ_ONLY_TOOLS as LOCAL_READONLY_TOOLS

            tools = [t for t in all_tools if t.name in LOCAL_READONLY_TOOLS]
            tools.append(ask_user_tool)
            tools.append(finish_tool)
            return tools

        if self.workers:
            worker_enum = [r.value for r in self.workers.keys()]
            tools.append(ToolDefinition(
                name="delegate_task",
                description=(
                    "Delegate a concrete subtask (search, edit, build, test) to an economical worker model. "
                    "Multiple delegations in one turn run in parallel only when their target_files are all "
                    "specified and mutually non-overlapping."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "worker_role": {
                            "type": "string",
                            "enum": worker_enum,
                            "description": "The role of the worker to assign the task to.",
                        },
                        "task_description": {
                            "type": "string",
                            "description": "Detailed task instructions, design constraints, and context.",
                        },
                        "target_files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional list of files/directories this task is expected to read/modify.",
                        },
                        "acceptance_criteria": {
                            "type": "string",
                            "description": "Optional verification criteria (e.g. specific tests or commands to pass).",
                        },
                    },
                    "required": ["worker_role", "task_description"],
                },
            ))
            tools.append(ToolDefinition(
                name="review_task",
                description=(
                    "Review a worker task result. When approved=false, sends feedback back to the same worker "
                    "(preserving its context) or escalates to a stronger worker via escalate_to."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "The ID of the task to review.",
                        },
                        "approved": {
                            "type": "boolean",
                            "description": "Whether the task result is approved.",
                        },
                        "feedback": {
                            "type": "string",
                            "description": "Specific revision instructions (when rejected) or review notes.",
                        },
                        "escalate_to": {
                            "type": "string",
                            "enum": worker_enum,
                            "description": "Optional stronger worker role to take over when rejecting a task.",
                        },
                    },
                    "required": ["task_id", "approved"],
                },
            ))
            if not self._taken_over:
                tools.append(ToolDefinition(
                    name="take_over",
                    description=(
                        "Unlock write and command execution tools so the Leader can intervene hands-on "
                        "when workers cannot finish a critical change or direct verification is needed."
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "reason": {
                                "type": "string",
                                "description": "Why hands-on takeover by the Leader is necessary.",
                            }
                        },
                        "required": ["reason"],
                    },
                ))

        tools.append(ask_user_tool)
        tools.append(finish_tool)
        return tools

    @staticmethod
    def _format_error_brief(err: Any, max_chars: int = 72) -> str:
        single = " ".join(str(err or "").replace("\r", " ").replace("\n", " ").split())
        if len(single) <= max_chars:
            return single
        return single[: max_chars - 3] + "..."

    @staticmethod
    def _prepare_leader_messages(
        messages: list[Message], *, context_window: Optional[int] = None
    ) -> list[Message]:
        """按执行角色实际窗口裁剪历史；未显式传窗口时保留 60k 字符兜底。"""
        if context_window is not None:
            return guard_messages_for_window(messages, context_window, task_index=1)
        total_chars = sum(_estimate_message_chars(m) for m in messages)
        if total_chars <= LEADER_CONTEXT_GUARD_CHARS:
            return messages

        result = list(messages)
        keep_start = max(1, len(result) - LEADER_KEEP_RECENT_MSGS)
        last_user_idx = max(
            (i for i, m in enumerate(result) if m.role == Role.USER),
            default=0,
        )
        for i in range(1, keep_start):
            msg = result[i]
            new_content = msg.content
            if msg.role == Role.TOOL and len(new_content or "") > LEADER_TOOL_TRUNCATE_AT:
                new_content = clip_tool_output(msg, LEADER_TOOL_KEEP_CHARS)
            # 仅清理前序用户轮次的 reasoning_content，保留当前活跃轮次以满足 DeepSeek 思考通道校验
            strip_rc = msg.reasoning_content is not None and i < last_user_idx
            if new_content != msg.content or strip_rc:
                result[i] = replace(
                    msg,
                    content=new_content,
                    reasoning_content=None if strip_rc else msg.reasoning_content,
                )
        return result

    def _resolve_worker_role(self, role_str: Any) -> Optional[ModelRole]:
        normalized = str(role_str or "").strip().lower()
        for role in self.workers:
            if role.value == normalized or role.name.lower() == normalized:
                return role
        return None

    async def execute(
        self,
        user_request: str,
        context: str = "",
        domain: str = "coding",
        intent: str = "auto",
        complexity: str = "auto",
    ) -> str:
        """执行 Leader-Worker 协作主流程。"""
        self.user_request = user_request
        self.context = context
        self.tasks = {}
        self._taken_over = False
        self._take_over_reason = ""
        self._shared_changes = []
        self._mutation_count = 0
        self.last_error = None

        leader_agent = self._pick_leader()
        if not leader_agent:
            self.last_error = "没有可用的模型。"
            return "错误：没有可用的模型。"
        self.workers = self._compute_workers()

        monitor = ui.create_leader_monitor(self.leader_role.value, self.max_steps)
        monitor.start_time = time.time()
        monitor.set_phase(f"统筹全局 (领域: {domain}, 意图: {intent}, 复杂度: {complexity})")

        if domain == "content":
            domain_instruction = "当前任务是内容创作/文档编写，请侧重于结构清晰、语言优美。"
        elif domain == "general":
            domain_instruction = "当前任务是通用问答，请直接回答问题，必要时调用工具验证。"
        else:
            domain_instruction = "当前任务是软件开发，请严格遵守代码规范，确保代码可运行。"

        if intent == "new":
            intent_instruction = "用户意图是【新建】，请从头开始设计和实现，确保架构合理。"
        elif intent == "modify":
            intent_instruction = "用户意图是【修改】，请先理解现有代码，只修改必要部分，保持风格一致。"
        elif intent == "qa":
            intent_instruction = "用户意图是【问答/咨询】，请提供准确、详尽的解答，必要时进行验证。"
        elif intent == "auto":
            intent_instruction = "请先根据用户请求和工作区现状判断任务属于新建、修改、排错还是问答，再制定计划。"
        else:
            intent_instruction = f"用户意图是【{intent}】，请灵活应对。"

        if complexity == "simple":
            complexity_instruction = "当前任务较简单，请快速完成，避免过度设计。"
        elif complexity == "moderate":
            complexity_instruction = "当前任务为中等复杂度，请注意代码结构，确保修改的稳健性。"
        elif complexity == "complex":
            complexity_instruction = "当前任务较为复杂，请先制定详细计划，分步骤执行，充分利用 Worker 的能力。"
        elif complexity == "auto":
            complexity_instruction = "请按实际任务规模合理规划步骤，避免过度设计。"
        else:
            complexity_instruction = ""

        workers_profile = self._format_workers_profile()
        if self.workers:
            role_guide = f"""你的定位与工具权限：
- 你是最强的 Leader，负责规划、设计决策、只读观察和结果审查。
- 搜索、批量编辑、构建和测试请优先通过 delegate_task 委派给更经济的 Worker。
- 默认仅提供只读工具与编排工具（delegate_task、review_task、take_over、ask_user、finish_task）。
- 同轮发出多个 delegate_task 时，只有所有任务都明确指定 target_files 且路径互不重叠才会并发执行，否则自动串行。
- 每次委派必须写明目标与约束，尽量提供 target_files 和 acceptance_criteria。
- review_task(approved=false) 会把反馈发回原 Worker 续跑；若需换更强 Worker 接力，传入 escalate_to。
- 如确需亲自修改文件或执行命令（如疑难兜底、关键修复），先调用 take_over(reason) 解锁写与命令工具。
- 全部工作完成并验收后，调用 finish_task(summary) 提交最终总结。

需求澄清规范（ask_user）：
- 先查后问：凡是能通过只读工具查明的现有项目结构、语言、依赖与风格，必须先自查，禁止打扰用户。
- 按需提问：需求明确时直接推进；仅当存在会显著影响架构、技术选型或变更范围的关键歧义时，才调用 ask_user（ask_user 仅由你统一对外使用，Worker 不会直接向用户提问）。
- 一次问清：尽量将核心问题合并为一次 ask_user 调用，并附上推荐选项与合理的 default_assumption。"""
        else:
            role_guide = """你的定位与工具权限：
- 当前无可用 Worker，你已拥有全部文件与命令工具，请自行完成任务。
- 全部工作完成并验收后，调用 finish_task(summary) 提交最终总结。

需求澄清规范（ask_user）：
- 先查后问：凡是能通过只读工具查明的现有项目结构、语言、依赖与风格，必须先自查，禁止打扰用户。
- 按需提问：需求明确时直接推进；仅当存在会显著影响架构、技术选型或变更范围的关键歧义时，才调用 ask_user。
- 一次问清：尽量将核心问题合并为一次 ask_user 调用，并附上推荐选项与合理的 default_assumption。"""

        if self.tool_registry.plan_mode:
            role_guide += (
                "\n\n只读规划模式（/plan）：\n"
                "- 当前仅开放本地只读工具、ask_user 与 finish_task，禁止修改文件或执行命令。\n"
                "- 请完成充分调研后，通过 finish_task(summary) 提交结构化执行方案（任务目标、涉及文件、设计要点、验证步骤）。"
            )

        system_prompt = build_leader_system_prompt(
            leader_role_value=self.leader_role.value,
            user_request=user_request,
            working_dir=self.working_dir,
            domain=domain,
            domain_instruction=domain_instruction,
            intent=intent,
            intent_instruction=intent_instruction,
            complexity=complexity,
            complexity_instruction=complexity_instruction,
            workers_profile=workers_profile,
            role_guide=role_guide,
            shell_rules=get_shell_syntax_rules(),
            context=context,
        )

        messages = [
            Message(role=Role.SYSTEM, content=system_prompt),
            Message(
                role=Role.USER,
                content=(
                    "任务开始。请先结合工作区现状理解需求；如需求明确则直接制定计划并推进，"
                    "如存在无法通过只读工具确定的关键歧义可先调用 ask_user 澄清。"
                ),
            ),
        ]

        step = 0
        idle_rounds = 0
        last_text = ""
        wrapping_up = False
        loop_detector = LoopDetector()

        def with_last(prefix: str) -> str:
            return f"{last_text}\n\n{prefix}" if last_text else prefix

        with ui.live_monitor(monitor, refresh_per_second=4):
            while self.max_steps is None or step < self.max_steps or wrapping_up:
                step += 1
                monitor.update_round(step, self.max_steps)
                monitor.set_phase(f"第 {step} 轮：Leader 思考中...")
                round_log = (
                    f"第 {step}/{self.max_steps} 轮开始"
                    if self.max_steps is not None
                    else f"第 {step} 轮开始"
                )
                monitor.add_log(round_log)

                tools = self._build_leader_tools(wrap_up_only=wrapping_up)
                try:
                    # _call_agent 在异常处理范围内按角色窗口及完整工具定义统一核算预算。
                    response = await self._call_agent(leader_agent, messages, tools, monitor)
                except Exception as e:
                    err_text = str(e).strip() or type(e).__name__
                    monitor.set_phase("Leader 调用失败")
                    monitor.add_log(f"Leader 出错：{self._format_error_brief(err_text, 200)}")
                    emit_runtime_log(
                        f"Leader（{self.leader_role.value}）调用失败：{self._format_error_brief(err_text, 120)}",
                        level="error",
                        category="leader",
                        role=self.leader_role.value,
                        detail=err_text,
                    )
                    err = f"Leader ({self.leader_role.value}) 调用失败: {err_text}"
                    self.last_error = err
                    return with_last(err)

                if response.content and response.content.strip():
                    last_text = response.content

                if wrapping_up:
                    for tc in response.tool_calls or []:
                        if tc.name == "finish_task":
                            args = tc.arguments if isinstance(tc.arguments, dict) else {}
                            summary = str(args.get("summary") or "").strip() or last_text or "任务已按要求收尾。"
                            monitor.set_phase("任务完成")
                            monitor.add_log("Leader 已按用户要求完成收尾")
                            return summary
                    monitor.set_phase("任务已收尾")
                    monitor.add_log("Leader 已结束本轮收尾输出")
                    return response.content or last_text or "任务已按要求收尾。"

                if not response.tool_calls:
                    content = response.content or ""
                    if _is_completion_reply(content):
                        monitor.set_phase("任务完成")
                        monitor.add_log("Leader 汇报任务已完成")
                        return content
                    idle_rounds += 1
                    if content.strip():
                        messages.append(response)
                    if idle_rounds >= MAX_IDLE_ROUNDS:
                        monitor.add_log("Leader 连续未产生动作，已停止")
                        has_completed_task = any(
                            t.status in ("completed", "reviewed")
                            for t in self.tasks.values()
                        )
                        if not last_text and not has_completed_task and not self._shared_changes:
                            monitor.set_phase("已停止（未产出结果）")
                            self.last_error = "Leader 未给出结果。"
                            return self.last_error
                        monitor.set_phase("已结束")
                        return last_text or "已完成已委派任务。"
                    monitor.add_log("Leader 仅回复文本，提示继续执行...")
                    if not messages or messages[-1].role != Role.USER:
                        messages.append(Message(role=Role.USER, content=CONTINUE_PROMPT))
                    continue

                idle_rounds = 0
                messages.append(response)

                finished_summary, tool_messages, turn_meta = await self._process_leader_tool_calls(
                    response.tool_calls, leader_agent, step, monitor
                )
                messages.extend(tool_messages)

                if finished_summary is not None:
                    monitor.set_phase("任务完成")
                    monitor.add_log("Leader 已通过 finish_task 提交总结")
                    return finished_summary

                if turn_meta["asked_user"]:
                    loop_detector.reset_after_user_guidance()
                else:
                    action, reason = loop_detector.record_turn(
                        response.tool_calls,
                        any_succeeded=turn_meta["any_succeeded"],
                        any_mutated=turn_meta["any_mutated"],
                        tool_messages=tool_messages,
                    )
                    if action == "warn":
                        monitor.add_log(f"环路预警：{reason}")
                        messages.append(Message(
                            role=Role.USER,
                            content=build_loop_warning_message(reason, allow_ask_user=True),
                        ))
                    elif action == "halt":
                        if self.interactive:
                            from .. import stats

                            s = stats.get_stats()
                            stats_summary = (
                                f"调用 {s.total_calls} 次 | Tokens: {s.format_total_tokens()}"
                                if s.total_calls > 0
                                else ""
                            )
                            choice, guidance = await ui.prompt_loop_intervention(
                                self.leader_role.value,
                                step,
                                reason,
                                stats_summary=stats_summary,
                            )
                            loop_detector.reset_after_user_guidance()
                            if choice == "continue":
                                monitor.add_log("用户选择继续执行")
                                messages.append(Message(
                                    role=Role.USER,
                                    content="用户选择继续执行。请换一种思路或工具推进，避免重复刚才的操作。",
                                ))
                            elif choice == "guide":
                                monitor.add_log("用户已补充指示，调整方向继续")
                                messages.append(Message(
                                    role=Role.USER,
                                    content=f"用户补充指示：{guidance}",
                                ))
                            elif choice == "finish":
                                wrapping_up = True
                                monitor.set_phase(f"第 {step} 轮：按用户要求收尾中...")
                                monitor.add_log("用户要求立即总结收尾")
                                messages.append(Message(
                                    role=Role.USER,
                                    content=(
                                        "请立即停止新的工具执行或委派，仅调用 finish_task(summary) "
                                        "汇总当前已完成工作、关键改动与遗留问题。"
                                    ),
                                ))
                            else:
                                monitor.set_phase("用户中止任务")
                                monitor.add_log("检测到循环/停滞，用户选择中止")
                                err = f"检测到循环或停滞（{reason}），用户已中止任务。"
                                self.last_error = err
                                return with_last(err)
                        else:
                            monitor.set_phase("已停止（检测到循环/停滞）")
                            monitor.add_log(f"循环停滞已自动停止：{reason}")
                            err = f"检测到循环或停滞（{reason}），已自动停止。"
                            self.last_error = err
                            return with_last(err)

            monitor.set_phase("已结束（达到最大轮数）")
        err = f"Leader 已达到最大轮数 ({self.max_steps})，任务可能未完成。"
        self.last_error = err
        return with_last(err)

    async def _process_leader_tool_calls(
        self,
        tool_calls: list[ToolCall],
        leader_agent: Any,
        step: int,
        monitor: Any,
    ) -> tuple[Optional[str], list[Message], dict[str, bool]]:
        """执行 Leader 本轮的一批工具调用；无路径冲突的委派自动并发执行。"""
        results_by_id: dict[str, Message] = {}
        valid_delegations: list[_PendingDelegation] = []
        prev_mutation_count = self._mutation_count
        asked_user = False
        any_succeeded = False
        any_mutated = False

        if self.workers and not self.tool_registry.plan_mode:
            for tc in tool_calls:
                if tc.name != "delegate_task" or tc.parse_error:
                    continue
                args = tc.arguments if isinstance(tc.arguments, dict) else {}
                task_desc = str(args.get("task_description") or "").strip()
                worker_role = self._resolve_worker_role(args.get("worker_role"))
                if not task_desc or worker_role is None:
                    continue
                valid_delegations.append(_PendingDelegation(
                    tool_call=tc,
                    worker_role=worker_role,
                    task_desc=task_desc,
                    target_files=_normalize_target_files(args.get("target_files")),
                    acceptance_criteria=str(args.get("acceptance_criteria") or "").strip(),
                ))

        parallel_ids: set[str] = set()
        if len(valid_delegations) >= 2:
            if _can_run_parallel([d.target_files for d in valid_delegations], working_dir=self.working_dir):
                parallel_ids = {d.tool_call.id for d in valid_delegations}
                prepared: list[tuple[_PendingDelegation, SubTask]] = []
                for d in valid_delegations:
                    task = self._register_subtask(d, step, monitor)
                    prepared.append((d, task))
                monitor.set_phase(f"第 {step} 轮：并行执行 {len(prepared)} 个子任务")
                monitor.add_log(f"并行执行 {len(prepared)} 个委派任务")
                emit_runtime_log(
                    f"并行委派 {len(prepared)} 个子任务：{', '.join(f'{t.id}({t.assigned_to.value})' for _, t in prepared)}",
                    category="leader",
                    role=self.leader_role.value,
                )

                outcomes = await asyncio.gather(
                    *(
                        self._execute_worker_task(task.id, monitor, enforce_target_files=True)
                        for _, task in prepared
                    ),
                    return_exceptions=True,
                )
                for (d, task), outcome in zip(prepared, outcomes):
                    if isinstance(outcome, BaseException):
                        task.status = "failed"
                        err_text = str(outcome).strip() or type(outcome).__name__
                        brief = self._format_error_brief(err_text, 64)
                        monitor.update_task(task.id, "failed", detail=f"执行异常: {brief}")
                        monitor.add_log(f"{task.id}（{task.assigned_to.value}）执行失败：{self._format_error_brief(err_text, 200)}")
                        emit_runtime_log(
                            f"{task.id}（{task.assigned_to.value}）并行执行异常：{brief}",
                            level="error",
                            category="worker",
                            role=task.assigned_to.value,
                            task_id=task.id,
                            detail=err_text,
                        )
                        content = f"Task {task.id} assigned to {task.assigned_to.value}.\nError in delegation: {err_text}"
                    else:
                        ok = task.status == "completed"
                        if ok:
                            any_succeeded = True
                            monitor.update_task(task.id, "completed", detail="")
                            monitor.add_log(f"{task.id}（{task.assigned_to.value}）已完成")
                        else:
                            err_text = task.history[-1].error if (task.history and task.history[-1].error) else ""
                            brief = self._format_error_brief(err_text, 64)
                            if brief:
                                monitor.update_task(task.id, "failed", detail=f"调用异常: {brief}")
                                monitor.add_log(f"{task.id}（{task.assigned_to.value}）失败：{self._format_error_brief(err_text, 200)}")
                            else:
                                monitor.update_task(task.id, "failed")
                                monitor.add_log(f"{task.id}（{task.assigned_to.value}）失败")
                        content = f"Task {task.id} assigned to {task.assigned_to.value}.\n{outcome}"
                    results_by_id[d.tool_call.id] = Message(
                        role=Role.TOOL, content=content, tool_call_id=d.tool_call.id
                    )
            else:
                monitor.add_log("target_files 存在重叠或未声明，改为串行委派")
                emit_runtime_log(
                    "target_files 存在重叠或未声明，委派改为串行执行",
                    category="leader",
                    role=self.leader_role.value,
                )

        finished_summary: Optional[str] = None
        for tc in tool_calls:
            if tc.id in parallel_ids:
                continue

            tool_name = tc.name
            args = tc.arguments if isinstance(tc.arguments, dict) else {}

            if tool_name in META_TOOLS and tc.parse_error:
                results_by_id[tc.id] = Message(
                    role=Role.TOOL,
                    content=f"Error: {tc.parse_error}。工具未执行，请重试。",
                    tool_call_id=tc.id,
                )
                continue

            if tool_name == "finish_task":
                summary = str(args.get("summary") or "").strip()
                finished_summary = summary or "任务已完成。"
                any_succeeded = True
                results_by_id[tc.id] = Message(
                    role=Role.TOOL, content="Task finalized.", tool_call_id=tc.id
                )
            elif tool_name == "ask_user":
                question = str(args.get("question") or "").strip()
                if not question:
                    results_by_id[tc.id] = Message(
                        role=Role.TOOL,
                        content="Error: question is required.",
                        tool_call_id=tc.id,
                    )
                    continue
                raw_options = args.get("options")
                options = (
                    [str(o).strip() for o in raw_options if o is not None and str(o).strip()]
                    if isinstance(raw_options, list)
                    else []
                )
                default_assumption = str(args.get("default_assumption") or "").strip()
                if not self.interactive:
                    monitor.add_log("非交互模式跳过 ask_user，采用默认方案")
                    if default_assumption:
                        content = f"当前为非交互模式，无法等待用户输入。请采用默认方案自行推进：{default_assumption}"
                    else:
                        content = "当前为非交互模式，无法等待用户输入。请采用最合理的默认方案自行推进。"
                else:
                    monitor.set_phase(f"第 {step} 轮：等待用户澄清需求...")
                    monitor.add_log("Leader 发起需求确认")
                    answer = await ui.ask_user(
                        leader_agent.role.value,
                        question,
                        options=options or None,
                        default_assumption=default_assumption,
                    )
                    content = f"用户回复：{answer}"
                    asked_user = True
                any_succeeded = True
                results_by_id[tc.id] = Message(
                    role=Role.TOOL, content=content, tool_call_id=tc.id
                )
            elif tool_name in ("take_over", "delegate_task", "review_task") and self.tool_registry.plan_mode:
                results_by_id[tc.id] = Message(
                    role=Role.TOOL,
                    content=f"Error: 当前处于只读规划模式 (/plan)，禁止调用 '{tool_name}'。",
                    tool_call_id=tc.id,
                )
            elif tool_name == "take_over":
                reason = str(args.get("reason") or "").strip() or "Leader 接管执行"
                any_mutated |= not self._taken_over
                self._taken_over = True
                self._take_over_reason = reason
                any_succeeded = True
                monitor.add_log(f"Leader 接管执行：{reason}")
                monitor.set_phase(f"第 {step} 轮：Leader 接管中")
                results_by_id[tc.id] = Message(
                    role=Role.TOOL,
                    content=f"已解锁全部写文件和命令执行工具（接管原因：{reason}）。后续轮次可直接调用。",
                    tool_call_id=tc.id,
                )
            elif tool_name == "delegate_task" and self.workers:
                prev_count = len(self.tasks)
                result_content = await self._handle_delegate(args, step, monitor)
                if len(self.tasks) > prev_count:
                    newest = list(self.tasks.values())[-1]
                    if newest.status == "completed":
                        any_succeeded = True
                results_by_id[tc.id] = Message(
                    role=Role.TOOL, content=result_content, tool_call_id=tc.id
                )
            elif tool_name == "review_task" and self.workers:
                target_id = args.get("task_id")
                was_reviewed = target_id in self.tasks and self.tasks[target_id].status == "reviewed"
                result_content = await self._handle_review(args, step, monitor)
                if (
                    not result_content.startswith("Error:")
                    and "已达到最大返工次数" not in result_content
                    and target_id in self.tasks
                ):
                    reviewed_status = self.tasks[target_id].status
                    if reviewed_status == "reviewed":
                        any_succeeded = True
                        any_mutated |= not was_reviewed
                    elif reviewed_status == "completed":
                        any_succeeded = True
                results_by_id[tc.id] = Message(
                    role=Role.TOOL, content=result_content, tool_call_id=tc.id
                )
            elif (
                tool_name not in READONLY_TOOLS
                and self.workers
                and not self._taken_over
            ):
                results_by_id[tc.id] = Message(
                    role=Role.TOOL,
                    content=(
                        f"Error: 工具 '{tool_name}' 当前未解锁。请优先使用 delegate_task 委派给 Worker，"
                        "如确需亲自操作请先调用 take_over(reason)。"
                    ),
                    tool_call_id=tc.id,
                )
            else:
                result = await self._run_workspace_tool(tc, leader_agent.role.value)
                if result.success:
                    any_succeeded = True
                monitor.add_log(f"工具：{tool_name}")
                results_by_id[tc.id] = result.to_message(tc.id)

        if self._mutation_count > prev_mutation_count:
            any_mutated = True
        ordered = [results_by_id[tc.id] for tc in tool_calls]
        turn_meta = {
            "asked_user": asked_user,
            "any_succeeded": any_succeeded,
            "any_mutated": any_mutated,
        }
        return finished_summary, ordered, turn_meta

    def _register_subtask(self, d: _PendingDelegation, step: int, monitor: Any) -> SubTask:
        task_id = f"task_{len(self.tasks) + 1}"
        task = SubTask(
            id=task_id,
            description=d.task_desc,
            assigned_to=d.worker_role,
            target_files=list(d.target_files),
            acceptance_criteria=d.acceptance_criteria,
        )
        self.tasks[task_id] = task
        monitor.add_task(task_id, d.task_desc, d.worker_role.value, "running")
        monitor.add_log(f"委派 {task_id} 给 {d.worker_role.value}：{d.task_desc[:40]}...")
        return task

    async def _handle_delegate(self, args: dict, step: int, monitor: Any) -> str:
        task_desc = str(args.get("task_description") or "").strip()
        if not task_desc:
            return "Error: task_description is required."

        worker_role = self._resolve_worker_role(args.get("worker_role"))
        if worker_role is None:
            valid = ", ".join(r.value for r in self.workers)
            return f"Error: Invalid worker role {args.get('worker_role')}. Valid roles: {valid}"

        task: Optional[SubTask] = None
        try:
            delegation = _PendingDelegation(
                tool_call=ToolCall("", "delegate_task", args),
                worker_role=worker_role,
                task_desc=task_desc,
                target_files=_normalize_target_files(args.get("target_files")),
                acceptance_criteria=str(args.get("acceptance_criteria") or "").strip(),
            )
            task = self._register_subtask(delegation, step, monitor)
            monitor.set_phase(f"第 {step} 轮：分派 {worker_role.value}")

            worker_result = await self._execute_worker_task(task.id, monitor)
            ok = task.status == "completed"
            if ok:
                monitor.update_task(task.id, "completed", detail="")
                monitor.add_log(f"{task.id}（{worker_role.value}）已完成")
            else:
                err_text = task.history[-1].error if (task.history and task.history[-1].error) else ""
                brief = self._format_error_brief(err_text, 64)
                if brief:
                    monitor.update_task(task.id, "failed", detail=f"调用异常: {brief}")
                    monitor.add_log(f"{task.id}（{worker_role.value}）失败：{self._format_error_brief(err_text, 200)}")
                else:
                    monitor.update_task(task.id, "failed")
                    monitor.add_log(f"{task.id}（{worker_role.value}）失败")
            return f"Task {task.id} assigned to {worker_role.value}.\n{worker_result}"
        except Exception as e:
            err_text = str(e).strip() or type(e).__name__
            if task is not None:
                brief = self._format_error_brief(err_text, 64)
                task.status = "failed"
                monitor.update_task(task.id, "failed", detail=f"委派异常: {brief}")
                monitor.add_log(f"{task.id}（{worker_role.value}）委派异常：{self._format_error_brief(err_text, 200)}")
                emit_runtime_log(
                    f"{task.id}（{worker_role.value}）委派异常：{brief}",
                    level="error",
                    category="worker",
                    role=worker_role.value,
                    task_id=task.id,
                    detail=err_text,
                )
            return f"Error in delegation: {err_text}"

    async def _handle_review(self, args: dict, step: int, monitor: Any) -> str:
        task_id = args.get("task_id")
        approved = _as_bool(args.get("approved"))
        feedback = str(args.get("feedback") or "").strip()
        escalate_raw = args.get("escalate_to")

        if task_id not in self.tasks:
            return f"Error: Task {task_id} not found."

        task = self.tasks[task_id]
        task.feedback = feedback

        if approved:
            task.status = "reviewed"
            task.messages = []
            monitor.update_task(task_id, "reviewed", detail="")
            monitor.add_log(f"审查 {task_id}：通过")
            return f"Task {task_id} marked as Approved."

        if task.revisions >= MAX_TOTAL_REVISIONS:
            task.status = "failed"
            monitor.update_task(task_id, "failed", detail="")
            monitor.add_log(f"审查 {task_id}：已达返工上限")
            return (
                f"Task {task_id} 已达到最大返工次数 ({MAX_TOTAL_REVISIONS})，不再自动续跑。"
                "请新建 delegate_task 交由更强 Worker 处理，或调用 take_over 亲自接管。"
            )

        escalated_to: Optional[ModelRole] = None
        if escalate_raw:
            escalated_to = self._resolve_worker_role(escalate_raw)
            if escalated_to is None:
                valid = ", ".join(r.value for r in self.workers)
                return f"Error: Invalid escalate_to role {escalate_raw}. Valid roles: {valid}"

        prev_record = task.history[-1] if task.history else None
        task.revisions += 1

        if escalated_to is not None:
            old_role = task.assigned_to.value
            task.assigned_to = escalated_to
            task.same_worker_revisions = 0
            task.messages = []
            monitor.add_task(task_id, task.description, escalated_to.value, "running")
            monitor.set_phase(f"第 {step} 轮：升级 {task_id} 至 {escalated_to.value}")
            monitor.add_log(f"{task_id} 从 {old_role} 升级至 {escalated_to.value}")
            worker_result = await self._execute_worker_task(
                task_id,
                monitor,
                handoff_note=feedback or "前序 Worker 未通过审查，请接力完成并验证。",
                prev_record=prev_record,
                prev_report=clip_head_tail(task.last_raw_report, 1500),
            )
            header = (
                f"Task {task_id} rejected and escalated from {old_role} to {escalated_to.value} "
                f"(revision {task.revisions}/{MAX_TOTAL_REVISIONS})."
            )
        else:
            task.same_worker_revisions += 1
            monitor.update_task(task_id, "running")
            monitor.set_phase(f"第 {step} 轮：返工 {task_id}（{task.assigned_to.value}）")
            monitor.add_log(
                f"返工 {task_id}（{task.assigned_to.value}，{task.revisions}/{MAX_TOTAL_REVISIONS}）"
            )
            worker_result = await self._execute_worker_task(
                task_id,
                monitor,
                revision_feedback=feedback or "请根据审查意见完善实现并重新验证。",
            )
            header = (
                f"Task {task_id} rejected and revised by {task.assigned_to.value} "
                f"(revision {task.revisions}/{MAX_TOTAL_REVISIONS})."
            )

        ok = task.status == "completed"
        if ok:
            monitor.update_task(task_id, "completed", detail="")
        else:
            err_text = task.history[-1].error if (task.history and task.history[-1].error) else ""
            brief = self._format_error_brief(err_text, 64)
            monitor.update_task(task_id, "failed", detail=f"调用异常: {brief}" if brief else None)

        curr_record = task.history[-1] if task.history else RunRecord()
        advisories = []
        stagnation = _detect_stagnation(prev_record, curr_record)
        if stagnation:
            advisories.append(f"[无进展预警] {stagnation}")
        elif task.same_worker_revisions >= SOFT_SAME_WORKER_REVISIONS:
            advisories.append(
                f"[升级建议] {task.assigned_to.value} 已连续返工 {task.same_worker_revisions} 次，"
                "如仍未收敛建议在 review_task 中指定 escalate_to 或调用 take_over 接管。"
            )

        parts = [header, worker_result] + advisories
        return "\n".join(parts)

    def _build_shared_changes_text(self) -> str:
        if not self._shared_changes:
            return "无"
        return "\n".join(f"- {item}" for item in self._shared_changes[-30:])

    def _build_worker_messages(
        self,
        task: SubTask,
        *,
        handoff_note: str = "",
        prev_record: Optional[RunRecord] = None,
        prev_report: str = "",
    ) -> list[Message]:
        target_text = ", ".join(task.target_files) if task.target_files else "未限定（请仅修改必要文件）"
        criteria_text = task.acceptance_criteria or "确保代码正确并按需要验证"
        extra_sections = []
        if prev_record is not None:
            extra_sections.append(f"前序尝试执行账单：\n{_format_run_ledger(prev_record)}")
        if prev_report:
            extra_sections.append(f"前序 Worker 排查汇报：\n{prev_report}")
        if handoff_note:
            extra_sections.append(f"Leader 移交与审查意见：\n{handoff_note}")
        extra_block = ("\n\n" + "\n\n".join(extra_sections)) if extra_sections else ""

        # 静态上下文固定在 SYSTEM 以保护同角色多子任务前缀缓存，动态任务与移交信息统一放在 USER
        system_prompt = build_worker_system_prompt(
            role_value=task.assigned_to.value,
            working_dir=self.working_dir,
            user_request=self.user_request,
            shell_rules=get_shell_syntax_rules(),
            context=self.context,
        )
        user_prompt = f"""Leader 分配给你一个子任务：
{task.description}

目标文件范围: {target_text}
验收标准: {criteria_text}

本轮已有变更（避免冲突或重复修改）:
{self._build_shared_changes_text()}{extra_block}

请开始执行任务。"""
        return [
            Message(role=Role.SYSTEM, content=system_prompt),
            Message(role=Role.USER, content=user_prompt),
        ]

    def _format_worker_return(self, task: SubTask, record: RunRecord, raw_text: str) -> str:
        ledger = _format_run_ledger(record)
        report = (raw_text or "").strip() or "（无正文汇报）"
        report = clip_head_tail(report, WORKER_REPORT_LIMIT)
        return f"{ledger}\n\n[Worker 汇报]\n{report}"

    @staticmethod
    def _extract_error_tail(text: str, max_chars: int = 300) -> str:
        single = " ".join((text or "").replace("\r", " ").replace("\n", " ").split())
        if len(single) <= max_chars:
            return single
        return "..." + single[-max_chars:]

    def _check_write_scope(
        self,
        tool_call: ToolCall,
        allowed_write_files: Optional[list[str]],
    ) -> Optional[str]:
        if not allowed_write_files:
            return None
        args = tool_call.arguments if isinstance(tool_call.arguments, dict) else {}
        if tool_call.name == "run_command":
            cmd = str(args.get("command") or "")
            if not is_readonly_command(cmd):
                return (
                    "并发写保护：当前任务与其他任务并行执行，禁止运行非只读命令以免产生写冲突。"
                    "请仅使用只读命令，或将该命令留待串行/整合阶段执行。"
                )
            return None
        if tool_call.name not in _WRITE_GUARD_TOOLS:
            return None
        candidates: list[str] = []
        if tool_call.name == "move_file":
            for key in ("source", "destination"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())
        elif tool_call.name == "copy_file":
            val = args.get("destination")
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
        else:
            for key in ("directory_path", "file_path", "path"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())

        root = Path(self.working_dir).resolve()
        for raw in candidates:
            target = Path(raw)
            if not target.is_absolute():
                target = root / raw
            try:
                rel = target.resolve().relative_to(root).as_posix()
            except (OSError, ValueError):
                return (
                    f"并发写保护：路径 '{raw}' 超出工作区或当前任务 target_files 范围 "
                    f"({', '.join(allowed_write_files)})。请勿越界修改，直接在汇报中上报 Leader。"
                )
            if not is_within_target_files(rel, allowed_write_files, working_dir=self.working_dir):
                return (
                    f"并发写保护：路径 '{raw}' 不在当前任务声明的 target_files 范围内 "
                    f"({', '.join(allowed_write_files)})。请勿越界修改共享文件，直接在汇报中上报 Leader。"
                )
        return None

    async def _run_workspace_tool(
        self,
        tool_call: ToolCall,
        role: str,
        record: Optional[RunRecord] = None,
        *,
        allowed_write_files: Optional[list[str]] = None,
    ) -> ToolResult:
        scope_err = self._check_write_scope(tool_call, allowed_write_files)
        if scope_err:
            if record is not None:
                _append_unique(record.failed_tools, f"{tool_call.name}(越界)")
                record.last_error_detail = self._extract_error_tail(scope_err)
            return ToolResult(False, "", scope_err)

        result = await self.tool_registry.execute(
            tool_call, self.working_dir, role=role
        )
        args = tool_call.arguments if isinstance(tool_call.arguments, dict) else {}
        path = str(args.get("file_path") or args.get("path") or args.get("destination") or "")
        cmd = str(args.get("command") or "")
        error_text = result.error or ""
        denied = (not result.success) and ("denied by user" in error_text.lower())

        changed = tool_changed_workspace(tool_call.name, result)
        if changed:
            self._mutation_count += 1

        if tool_call.name == "run_command":
            status = "denied" if denied else ("ok" if result.success else "failed")
            short_cmd = cmd[:80] + ("..." if len(cmd) > 80 else "")
            if record is not None:
                record.commands.append((short_cmd, status))
                if denied:
                    _append_unique(record.denied_tools, tool_call.name)
                elif not result.success:
                    _append_unique(record.failed_tools, f"run_command({short_cmd})")
                    record.last_error_detail = self._extract_error_tail(result.error or result.output)
            if result.success:
                _append_unique(self._shared_changes, f"[{role}] 命令 `{short_cmd}` ({status})")
                if self.work_history is not None and cmd:
                    self.work_history.add_command(cmd)
        elif result.success:
            if not changed:
                return result
            meta = result.metadata if isinstance(result.metadata, dict) else {}
            is_created = bool(meta.get("created", True))
            actual_target = str(meta.get("target_path") or path)
            if tool_call.name == "write_file" and path:
                if record is not None:
                    _append_unique(record.files_created if is_created else record.files_modified, path)
                action_label = "创建" if is_created else "覆盖写入"
                _append_unique(self._shared_changes, f"[{role}] {action_label} {path}")
                if self.work_history is not None:
                    if is_created:
                        self.work_history.add_file_created(path)
                    else:
                        self.work_history.add_file_modified(path)
                if self.memory is not None:
                    bucket = self.memory.files_created if is_created else self.memory.files_modified
                    if isinstance(bucket, list):
                        _append_unique(bucket, path)
            elif tool_call.name == "edit_file" and path:
                if record is not None:
                    _append_unique(record.files_modified, path)
                _append_unique(self._shared_changes, f"[{role}] 修改 {path}")
                if self.work_history is not None:
                    self.work_history.add_file_modified(path)
                if self.memory is not None and hasattr(self.memory, "files_modified"):
                    _append_unique(self.memory.files_modified, path)
            elif tool_call.name == "delete_file" and path:
                if record is not None:
                    _append_unique(record.files_deleted, path)
                _append_unique(self._shared_changes, f"[{role}] 删除 {path}")
                if self.work_history is not None:
                    self.work_history.add_file_deleted(path)
            elif tool_call.name in ("move_file", "copy_file") and actual_target:
                if record is not None:
                    _append_unique(record.files_created if is_created else record.files_modified, actual_target)
                _append_unique(self._shared_changes, f"[{role}] {tool_call.name} {actual_target}")
                if self.work_history is not None:
                    if is_created:
                        self.work_history.add_file_created(actual_target)
                    else:
                        self.work_history.add_file_modified(actual_target)
                    if tool_call.name == "move_file":
                        src = str(args.get("source") or "")
                        if src:
                            self.work_history.add_file_deleted(src)
        else:
            if record is not None:
                if denied:
                    _append_unique(record.denied_tools, f"{tool_call.name}({path})" if path else tool_call.name)
                else:
                    _append_unique(record.failed_tools, f"{tool_call.name}({path})" if path else tool_call.name)
                    record.last_error_detail = self._extract_error_tail(result.error or result.output)

        return result

    async def _execute_worker_task(
        self,
        task_id: str,
        monitor: Any = None,
        *,
        revision_feedback: str = "",
        handoff_note: str = "",
        prev_record: Optional[RunRecord] = None,
        prev_report: str = "",
        enforce_target_files: bool = False,
    ) -> str:
        """执行新建、返工或升级后的 Worker 子任务，并返回客观账单与精炼汇报。"""
        task = self.tasks[task_id]
        record = RunRecord()
        worker_agent = self.agents.get(task.assigned_to)

        if not worker_agent:
            task.status = "failed"
            record.error = "Worker agent not found."
            task.history.append(record)
            formatted = self._format_worker_return(task, record, f"Error: {record.error}")
            task.result = formatted
            return formatted

        if monitor:
            monitor.update_task(task_id, "running", detail="启动中")
            monitor.add_log(f"Worker {task.assigned_to.value} 开始执行 {task_id}")
        emit_runtime_log(
            f"Worker {task.assigned_to.value} 开始执行 {task_id}",
            category="worker",
            role=task.assigned_to.value,
            task_id=task_id,
            detail=self._format_error_brief(task.description, 400),
        )

        if revision_feedback and task.messages:
            messages = task.messages
            feedback_msg = (
                f"Leader 审查未通过，请根据以下意见返工并重新验证：\n{revision_feedback}\n\n"
                f"当前共享变更:\n{self._build_shared_changes_text()}"
            )
            if messages[-1].role == Role.USER:
                messages[-1] = Message(
                    role=Role.USER, content=f"{messages[-1].content or ''}\n\n{feedback_msg}"
                )
            else:
                messages.append(Message(role=Role.USER, content=feedback_msg))
        else:
            messages = self._build_worker_messages(
                task,
                handoff_note=handoff_note or revision_feedback,
                prev_record=prev_record,
                prev_report=prev_report,
            )
            task.messages = messages

        tools = [
            t for t in self.tool_registry.get_all_definitions() if t.name != "todo_write"
        ]
        allowed_writes = task.target_files if (enforce_target_files and task.target_files) else None
        last_content = ""
        had_successful_tool = False
        worker_loop_detector = LoopDetector()

        for _ in range(MAX_WORKER_STEPS):
            record.steps_used += 1
            try:
                response = await self._call_agent(
                    worker_agent,
                    messages,
                    tools,
                    monitor,
                    task_id=task_id,
                    is_worker=True,
                )
            except Exception as e:
                err_text = str(e).strip() or type(e).__name__
                brief = self._format_error_brief(err_text, 64)
                task.status = "failed"
                record.error = err_text
                task.last_raw_report = last_content or f"Worker error: {err_text}"
                task.history.append(record)
                if monitor:
                    monitor.update_task(task_id, "failed", detail=f"调用异常: {brief}")
                    monitor.add_log(
                        f"{task_id}（{worker_agent.role.value}）调用异常：{self._format_error_brief(err_text, 200)}"
                    )
                emit_runtime_log(
                    f"Worker {worker_agent.role.value} 执行 {task_id} 调用异常：{brief}",
                    level="error",
                    category="worker",
                    role=worker_agent.role.value,
                    task_id=task_id,
                    detail=err_text,
                )
                formatted = self._format_worker_return(task, record, f"Worker error: {err_text}")
                task.result = formatted
                return formatted

            if response.content and response.content.strip():
                last_content = response.content

            if not response.tool_calls:
                if not (response.content or "").strip() and not had_successful_tool and not last_content:
                    task.status = "failed"
                    record.error = "Worker 返回空响应且无成功工具执行"
                    task.last_raw_report = record.error
                    task.history.append(record)
                    if monitor:
                        monitor.update_task(task_id, "failed", detail="空响应")
                    emit_runtime_log(
                        f"Worker {worker_agent.role.value} 执行 {task_id} 返回空响应",
                        level="error",
                        category="worker",
                        role=worker_agent.role.value,
                        task_id=task_id,
                    )
                    formatted = self._format_worker_return(task, record, record.error)
                    task.result = formatted
                    return formatted
                raw_done = (response.content or "").strip() or last_content or "已完成工具执行。"
                if response.content and response.content.strip():
                    messages.append(response)
                task.status = "completed"
                task.last_raw_report = raw_done
                task.history.append(record)
                first_line = next((line.strip() for line in raw_done.splitlines() if line.strip()), "")
                if first_line:
                    _append_unique(
                        self._shared_changes,
                        f"[{worker_agent.role.value}] 完成 {task.id}: {first_line[:120]}",
                    )
                if monitor:
                    monitor.update_task(task_id, "completed", detail="")
                emit_runtime_log(
                    f"Worker {worker_agent.role.value} 完成 {task_id}（{record.steps_used} 步）",
                    category="worker",
                    role=worker_agent.role.value,
                    task_id=task_id,
                    detail=first_line[:300] if first_line else "",
                )
                formatted = self._format_worker_return(task, record, raw_done)
                task.result = formatted
                return formatted

            messages.append(response)
            turn_succeeded = False
            turn_mutated = False
            for tool_call in response.tool_calls:
                if monitor:
                    monitor.update_task(task_id, "running", detail=f"执行 {tool_call.name}")
                result = await self._run_workspace_tool(
                    tool_call,
                    worker_agent.role.value,
                    record=record,
                    allowed_write_files=allowed_writes,
                )
                if result.success:
                    had_successful_tool = True
                    turn_succeeded = True
                    turn_mutated |= tool_changed_workspace(tool_call.name, result)
                messages.append(result.to_message(tool_call.id))

            action, reason = worker_loop_detector.record_turn(
                response.tool_calls,
                any_succeeded=turn_succeeded,
                any_mutated=turn_mutated,
                tool_messages=messages[-len(response.tool_calls):],
            )
            if action == "warn":
                messages.append(Message(
                    role=Role.USER,
                    content=build_loop_warning_message(reason, allow_ask_user=False),
                ))
                emit_runtime_log(
                    f"Worker {worker_agent.role.value} 执行 {task_id} 触发环路预警：{reason}",
                    level="warn",
                    category="worker",
                    role=worker_agent.role.value,
                    task_id=task_id,
                )
            elif action == "halt":
                err_text = f"检测到循环或停滞：{reason}"
                brief = self._format_error_brief(err_text, 64)
                task.status = "failed"
                record.error = err_text
                task.last_raw_report = last_content or err_text
                task.history.append(record)
                if monitor:
                    monitor.update_task(task_id, "failed", detail=f"循环停滞: {brief}")
                    monitor.add_log(
                        f"{task_id}（{worker_agent.role.value}）循环停滞：{self._format_error_brief(err_text, 200)}"
                    )
                emit_runtime_log(
                    f"Worker {worker_agent.role.value} 执行 {task_id} 循环停滞：{brief}",
                    level="warn",
                    category="worker",
                    role=worker_agent.role.value,
                    task_id=task_id,
                    detail=err_text,
                )
                formatted = self._format_worker_return(task, record, err_text)
                task.result = formatted
                return formatted

        task.status = "failed"
        record.hit_max_steps = True
        note = "（Worker 达到最大步数，任务可能未完成）"
        raw_text = f"{last_content}\n{note}" if last_content else note
        task.last_raw_report = raw_text
        task.history.append(record)
        if monitor:
            monitor.update_task(task_id, "failed", detail="达到步数上限")
        formatted = self._format_worker_return(task, record, raw_text)
        task.result = formatted
        return formatted

    async def _call_agent(
        self,
        agent: Any,
        messages: list[Message],
        tools: list[ToolDefinition] = None,
        monitor: Any = None,
        *,
        task_id: Optional[str] = None,
        is_worker: bool = False,
    ) -> Message:
        """流式调用模型代理；Worker 模式下仅更新状态，不输出任何具体正文或字数。"""
        from .. import stats
        client = agent.client
        role_name = agent.role.value
        messages, max_tokens = fit_model_request(
            messages, tools, int(getattr(agent, "context_window", 0) or DEFAULT_CONTEXT_WINDOW),
            agent.max_tokens or self.max_tokens,
        )
        stats.record_call(role=role_name)

        if is_worker:
            last_state = [""]

            def set_worker_state(state: str):
                if monitor and task_id and state != last_state[0]:
                    last_state[0] = state
                    monitor.update_task(task_id, "running", detail=state)

            def on_worker_content(_c: str) -> None:
                set_worker_state("生成中")

            # Worker 不直接把流式正文回显到对话时间线，中途断流后可以安全重连
            on_worker_content._retry_safe = True  # type: ignore[attr-defined]

            set_worker_state("思考中")
            response = await client.chat_stream(
                messages=messages,
                tools=tools,
                max_tokens=max_tokens,
                temperature=self.temperature,
                on_content=on_worker_content,
                on_thinking=lambda _t: set_worker_state("思考中"),
                on_tool_update=lambda name, _a: set_worker_state(f"准备 {name}") if name else None,
            )
            stats.record_usage(role_name, getattr(response, "usage", None))
            return response

        if monitor:
            monitor.add_log(f"{role_name} 思考中...")

        chars = 0

        def progress(n: int):
            nonlocal chars
            chars += n
            if monitor:
                monitor.set_phase(f"{role_name} 输出中... {chars} 字")

        # 监控面板活跃时自动禁用流式实时会话，避免双 Live 冲突
        with ui.create_live_session() as session:
            def on_content(c: str):
                session.update_content(c)
                progress(len(c))

            def on_thinking(t: str):
                session.update_thinking(t)
                progress(len(t))

            response = await client.chat_stream(
                messages=messages,
                tools=tools,
                max_tokens=max_tokens,
                temperature=self.temperature,
                on_content=on_content,
                on_thinking=on_thinking,
                on_tool_update=session.update_tool,
            )
            stats.record_usage(role_name, getattr(response, "usage", None))
            return response
