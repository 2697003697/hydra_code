"""
Leader-Worker collaboration mode.
A designated Leader model manages the entire process, delegating tasks to Worker models.
"""

import time
from dataclasses import dataclass
from typing import Any

from .roles import ModelRole
from ..clients import Message, Role, ToolDefinition
from ..tools import ToolRegistry
from ..ui import console, ui


MAX_WORKER_STEPS = 15
MAX_IDLE_ROUNDS = 2
CONTINUE_PROMPT = (
    "请继续：需要操作时调用工具或使用 delegate_task 分派任务；"
    "如果任务已经全部完成，请回复“任务完成”并给出总结。"
)


@dataclass
class SubTask:
    id: str
    description: str
    assigned_to: ModelRole
    status: str = "pending"  # pending, assigned, completed, failed, reviewed
    result: str = ""
    feedback: str = ""


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "y", "1")
    return bool(value)


class LeaderCollaborator:
    """
    Implements the Leader-Worker pattern.
    The Leader model (default: Opus) plans, delegates, and reviews work.
    """

    def __init__(
        self,
        agents: dict[ModelRole, Any],
        tool_registry: ToolRegistry,
        working_dir: str,
        leader_role: ModelRole = ModelRole.OPUS,
        max_tokens: int = 4096,
        temperature: float = 0.0,
    ):
        self.agents = agents
        self.tool_registry = tool_registry
        self.working_dir = working_dir
        self.leader_role = leader_role
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.workers = self._compute_workers()
        self.tasks: dict[str, SubTask] = {}
        self.max_steps = 15
        self.user_request = ""
        self.context = ""

    def _compute_workers(self) -> dict[ModelRole, Any]:
        return {r: a for r, a in self.agents.items() if r != self.leader_role}

    def _pick_leader(self):
        leader_agent = self.agents.get(self.leader_role)
        if leader_agent:
            return leader_agent
        if not self.agents:
            return None
        # Fallback order: Opus -> Sonnet -> Pro -> Fast -> anything available
        for role in [ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO, ModelRole.FAST]:
            if role in self.agents:
                self.leader_role = role
                break
        else:
            self.leader_role = next(iter(self.agents.keys()))
        ui.print_phase("Leader Mode", f"Fallback to Leader ({self.leader_role.value})")
        return self.agents[self.leader_role]

    async def execute(self, user_request: str, context: str = "", domain: str = "coding", intent: str = "new", complexity: str = "complex") -> str:
        """Execute the Leader-Worker workflow."""
        self.user_request = user_request
        self.context = context

        leader_agent = self._pick_leader()
        if not leader_agent:
            return "Error: No models available."
        self.workers = self._compute_workers()

        monitor = ui.create_leader_monitor(self.leader_role.value, self.max_steps)
        monitor.start_time = time.time()
        monitor.set_phase(f"统筹全局 (领域: {domain}, 意图: {intent}, 复杂度: {complexity})")

        # System prompt for the Leader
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
        else:
            intent_instruction = f"用户意图是【{intent}】，请灵活应对。"

        if complexity == "simple":
            complexity_instruction = "当前任务较简单，请快速完成，避免过度设计。"
        elif complexity == "moderate":
            complexity_instruction = "当前任务为中等复杂度，请注意代码结构，确保修改的稳健性。"
        elif complexity == "complex":
            complexity_instruction = "当前任务较为复杂，请先制定详细计划，分步骤执行，充分利用 Worker 的能力。"
        else:
            complexity_instruction = ""

        if self.workers:
            workers_text = ", ".join(r.value for r in self.workers.keys())
            tool_lines = "- 任务分派工具 (delegate_task)\n- 任务审查工具 (review_task)"
        else:
            workers_text = "无（请自行完成全部工作）"
            tool_lines = ""

        system_prompt = f"""你是团队的 Leader ({self.leader_role.value})。
你负责完成用户请求："{user_request}"。
工作目录: {self.working_dir}

任务领域: {domain}
{domain_instruction}

任务意图: {intent}
{intent_instruction}

任务复杂度: {complexity}
{complexity_instruction}

你有以下下属 (Workers) 可供调遣：
{workers_text}

你的职责：
1. 分析任务，决定是自己做还是分派给 Worker。
2. 如果分派任务，请明确任务描述和验收标准。
3. 审查 Worker 的提交结果。
4. 整合所有成果，向用户汇报。

可用工具：
- 标准文件/命令工具 (read_file, write_file, run_command 等)
{tool_lines}

当前上下文：
{context}

请一步步思考并行动。
如果任务已完成，请直接回复"任务完成"并总结。
"""

        messages = [
            Message(role=Role.SYSTEM, content=system_prompt),
            Message(role=Role.USER, content="任务开始。请分析需求并制定计划。")
        ]

        # Prepare tools
        tools = self.tool_registry.get_all_definitions()

        # Delegation tools only make sense when there is somebody to delegate to.
        if self.workers:
            delegate_tool = ToolDefinition(
                name="delegate_task",
                description="Delegate a subtask to a worker model.",
                parameters={
                    "type": "object",
                    "properties": {
                        "worker_role": {
                            "type": "string",
                            "enum": [r.value for r in self.workers.keys()],
                            "description": "The role of the worker to assign the task to."
                        },
                        "task_description": {
                            "type": "string",
                            "description": "Detailed description of the task."
                        }
                    },
                    "required": ["worker_role", "task_description"]
                }
            )

            review_tool = ToolDefinition(
                name="review_task",
                description="Review the result of a completed subtask.",
                parameters={
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "The ID of the task to review."
                        },
                        "approved": {
                            "type": "boolean",
                            "description": "Whether the task result is approved."
                        },
                        "feedback": {
                            "type": "string",
                            "description": "Feedback for the worker (if rejected) or comments (if approved)."
                        }
                    },
                    "required": ["task_id", "approved"]
                }
            )

            tools = tools + [delegate_tool, review_tool]

        step = 0
        idle_rounds = 0
        last_text = ""

        def with_last(prefix: str) -> str:
            return f"{last_text}\n\n{prefix}" if last_text else prefix

        with ui.live_monitor(monitor, refresh_per_second=4):
            while step < self.max_steps:
                step += 1
                monitor.update_round(step, self.max_steps)
                monitor.set_phase(f"Round {step}: Leader 思考中...")
                monitor.add_log(f"Round {step}/{self.max_steps} started")

                # Leader thinks and acts. Errors end the run instead of looping on them.
                try:
                    response = await self._call_agent(leader_agent, messages, tools, monitor)
                except Exception as e:
                    monitor.add_log(f"Leader error: {e}")
                    return with_last(f"Leader ({self.leader_role.value}) 调用失败: {e}")

                if response.content and response.content.strip():
                    last_text = response.content

                if not response.tool_calls:
                    content = response.content or ""
                    content_lower = content.lower()
                    if "任务完成" in content_lower or "task completed" in content_lower:
                        monitor.set_phase("任务完成")
                        monitor.add_log("Leader reported task completion")
                        return content
                    idle_rounds += 1
                    if content.strip():
                        messages.append(response)
                    if idle_rounds >= MAX_IDLE_ROUNDS:
                        monitor.add_log("Leader produced no actions, stopping")
                        return last_text or "Leader 未给出结果。"
                    monitor.add_log("Leader replied (no tools), asking to continue...")
                    if not messages or messages[-1].role != Role.USER:
                        messages.append(Message(role=Role.USER, content=CONTINUE_PROMPT))
                    continue

                idle_rounds = 0
                messages.append(response)

                # Handle Tool Calls. Every call must receive exactly one TOOL message.
                for tool_call in response.tool_calls:
                    tool_name = tool_call.name
                    args = tool_call.arguments if isinstance(tool_call.arguments, dict) else {}

                    if tool_name in ("delegate_task", "review_task") and tool_call.parse_error:
                        messages.append(Message(
                            role=Role.TOOL,
                            content=f"Error: {tool_call.parse_error}。工具未执行，请重试。",
                            tool_call_id=tool_call.id,
                        ))
                        continue

                    if tool_name == "delegate_task" and self.workers:
                        result_content = await self._handle_delegate(args, step, monitor)
                    elif tool_name == "review_task" and self.workers:
                        result_content = self._handle_review(args, monitor)
                    else:
                        result = await self.tool_registry.execute(
                            tool_call, self.working_dir, role=leader_agent.role.value
                        )
                        monitor.add_log(f"Tool: {tool_name}")
                        messages.append(result.to_message(tool_call.id))
                        continue

                    messages.append(Message(
                        role=Role.TOOL,
                        content=result_content,
                        tool_call_id=tool_call.id
                    ))

        return with_last(f"Leader 已达到最大轮数 ({self.max_steps})，任务可能未完成。")

    async def _handle_delegate(self, args: dict, step: int, monitor) -> str:
        worker_role_str = args.get("worker_role")
        task_desc = args.get("task_description") or ""
        if not task_desc:
            return "Error: task_description is required."

        worker_role = None
        normalized = str(worker_role_str or "").strip().lower()
        for r in self.workers:
            if r.value == normalized or r.name.lower() == normalized:
                worker_role = r
                break
        if worker_role is None:
            valid = ", ".join(r.value for r in self.workers)
            return f"Error: Invalid worker role {worker_role_str}. Valid roles: {valid}"

        try:
            task_id = f"task_{len(self.tasks) + 1}"
            self.tasks[task_id] = SubTask(task_id, task_desc, worker_role)
            monitor.add_task(task_id, task_desc, worker_role.value, "running")
            monitor.set_phase(f"Round {step}: 分派 {worker_role.value}")
            monitor.add_log(f"Delegating {task_id} to {worker_role.value}: {task_desc[:40]}...")

            worker_result = await self._execute_worker_task(task_id, monitor)
            ok = self.tasks[task_id].status == "completed"
            monitor.update_task(task_id, "completed" if ok else "failed")
            monitor.add_log(f"{task_id} {'completed' if ok else 'failed'} by {worker_role.value}")
            return f"Task {task_id} assigned to {worker_role.value}.\nExecution Result:\n{worker_result}"
        except Exception as e:
            return f"Error in delegation: {e}"

    def _handle_review(self, args: dict, monitor) -> str:
        task_id = args.get("task_id")
        approved = _as_bool(args.get("approved"))
        feedback = args.get("feedback", "") or ""

        if task_id in self.tasks:
            task = self.tasks[task_id]
            task.status = "reviewed" if approved else "failed"
            task.feedback = feedback
            status_str = "Approved" if approved else "Rejected"
            monitor.update_task(task_id, "reviewed" if approved else "failed")
            monitor.add_log(f"Review {task_id}: {status_str}")
            return f"Task {task_id} marked as {status_str}."
        return f"Error: Task {task_id} not found."

    async def _execute_worker_task(self, task_id: str, monitor=None) -> str:
        """Execute a task assigned to a worker."""
        task = self.tasks[task_id]
        worker_agent = self.agents.get(task.assigned_to)

        if not worker_agent:
            task.status = "failed"
            return "Error: Worker agent not found."

        if monitor:
            monitor.add_log(f"Worker {task.assigned_to.value} starting: {task.description[:30]}...")

        system_prompt = f"""你是 {task.assigned_to.value}。
Leader 分配给你一个任务：
{task.description}

用户的原始请求：{self.user_request}
工作目录: {self.working_dir}

当前上下文：
{self.context}

请使用工具完成任务，并详细汇报结果。
"""
        messages = [
            Message(role=Role.SYSTEM, content=system_prompt),
            Message(role=Role.USER, content="开始执行任务。")
        ]

        tools = self.tool_registry.get_all_definitions()
        last_content = ""

        for _ in range(MAX_WORKER_STEPS):
            try:
                response = await self._call_agent(worker_agent, messages, tools, monitor)
            except Exception as e:
                task.status = "failed"
                return f"Worker error: {e}"

            messages.append(response)
            if response.content and response.content.strip():
                last_content = response.content

            if not response.tool_calls:
                task.result = response.content or ""
                task.status = "completed"
                return response.content or "Task completed (no content)"

            for tool_call in response.tool_calls:
                result = await self.tool_registry.execute(
                    tool_call, self.working_dir, role=worker_agent.role.value
                )
                if monitor:
                    monitor.add_log(f"Worker tool: {tool_call.name}")
                messages.append(result.to_message(tool_call.id))

        task.status = "failed"
        note = "（Worker 达到最大步数，任务可能未完成）"
        return f"{last_content}\n{note}" if last_content else note

    async def _call_agent(self, agent: Any, messages: list[Message], tools: list[ToolDefinition] = None, monitor=None) -> Message:
        """Call an agent with streaming. Errors propagate to the caller."""
        from .. import stats
        client = agent.client
        role_name = agent.role.value
        stats.record_call(role=role_name)

        if monitor:
            monitor.add_log(f"{role_name} thinking...")

        chars = 0

        def progress(n: int):
            nonlocal chars
            chars += n
            if monitor:
                monitor.set_phase(f"{role_name} 输出中… {chars} 字")

        # The live stream is disabled automatically while the monitor is active.
        with ui.create_live_session() as session:
            def on_content(c: str):
                session.update_content(c)
                progress(len(c))

            def on_thinking(t: str):
                session.update_thinking(t)
                progress(len(t))

            return await client.chat_stream(
                messages=messages,
                tools=tools,
                max_tokens=agent.max_tokens or self.max_tokens,
                temperature=self.temperature,
                on_content=on_content,
                on_thinking=on_thinking,
                on_tool_update=session.update_tool,
            )
