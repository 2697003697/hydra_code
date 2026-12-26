"""将请求路由至单模型、Leader 主从协作或 Parallel 并行协作。"""

import asyncio
import inspect
import json
import re
import time
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from rich.markup import escape

from .roles import ModelRole
from .parallel import ParallelCollaborator
from .leader import LeaderCollaborator
from .loop_guard import (
    LoopDetector,
    build_loop_warning_message,
    is_interactive_terminal,
    resolve_max_turns,
)
from .utils import extract_json as _extract_json
from ..clients import BaseClient, Message, Role, ToolCall, ToolDefinition, create_client
from ..codebase import WorkHistory, get_smart_context, load_project_instructions
from ..config import Config
from ..prompts import (
    build_main_system_prompt,
    build_verify_after_edit_nudge,
    is_code_file,
)
from ..reasoning import use_reasoning_effort_override
from ..tools import ToolRegistry, get_default_tools
from ..tools.command_tools import get_shell_syntax_rules
from .. import stats
from ..ui import console, ui


class TaskComplexity(Enum):
    SIMPLE = "simple"
    MODERATE = "moderate"
    COMPLEX = "complex"


@dataclass
class ModelAgent:
    role: ModelRole
    model_name: str
    client: BaseClient
    max_tokens: Optional[int] = None
    description: str = ""


ROUTING_PROMPT = """你是任务路由分析助手，负责判断用户请求的复杂度、任务类型和建议执行策略：

用户请求: {user_input}

上下文提示:
{context_hint}

- complexity:
  - simple: 简单任务（问答、单个文件、小改动等）
  - moderate: 中等任务（多步修改、小型功能开发、Bug 修复）
  - complex: 复杂任务（大型项目、架构设计、全栈开发）

- domain:
  - coding: 编程任务（代码、软件、工具、Debug）
  - content: 内容创作（文章、报告、策划、翻译、分析）
  - general: 通用问题（逻辑推理、常识问答）

- intent:
  - new: 从头创建新项目/新文件/新内容 (Greenfield)
  - modify: 修改/更新/重构现有内容 (Brownfield, e.g. "update readme", "fix bug")
  - qa: 纯问答/解释

- strategy:
  - single: 简单任务，单模型即可直接完成
  - leader: 中等/复杂任务默认策略，由强 Leader 统筹、经济 Worker 执行
  - parallel: 仅当任务明确属于“多模块从零搭建”或“分章节长文并行创作”时使用

仅输出一行合法JSON，禁止任何解释、问候语或Markdown代码块。必须直接以{{开头，以}}结尾：
{{"complexity": "simple/moderate/complex", "domain": "coding/content/general", "intent": "new/modify/qa", "strategy": "single/leader/parallel", "reason": "理由"}}
"""


@dataclass
class RoutingResult:
    complexity: TaskComplexity
    domain: str
    intent: str
    reason: str
    strategy: str = ""


_CONTENT_KEYWORDS = (
    "文章", "论文", "报告", "博客", "大纲", "章节", "策划",
    "撰写", "翻译", "小说", "故事", "教程", "总结文档", "readme", "文档",
)
_CODING_KEYWORDS = (
    "代码", "函数", "类", "api", "bug", "python", "javascript", "typescript",
    "html", "css", "react", "vue", "测试", "重构", "脚本", "模块", "cli", "程序",
)


def _infer_parallel_domain(user_request: str) -> str:
    text = (user_request or "").lower()
    if any(k in text for k in _CODING_KEYWORDS):
        return "coding"
    if any(k in text for k in _CONTENT_KEYWORDS):
        return "content"
    return "coding"


def _select_recent_messages(
    recent_messages: Optional[list[Message]],
    char_budget: int = 12000,
) -> list[Message]:
    if not recent_messages:
        return []
    body = [m for m in recent_messages if m.role != Role.SYSTEM]
    if not body:
        return []
    turns: list[list[Message]] = []
    for m in body:
        if m.role == Role.USER or not turns:
            turns.append([m])
        else:
            turns[-1].append(m)
    while turns and turns[-1] and turns[-1][-1].role == Role.USER:
        turns.pop()
    kept: list[list[Message]] = []
    used = 0
    for turn in reversed(turns):
        size = 0
        for m in turn:
            size += len(m.content or "")
            for tc in m.tool_calls or []:
                try:
                    size += len(json.dumps(tc.arguments, ensure_ascii=False))
                except (TypeError, ValueError):
                    size += len(str(tc))
        if used + size > char_budget:
            break
        kept.append(turn)
        used += size
    return [replace(m, reasoning_content=None) for turn in reversed(kept) for m in turn]


class DynamicCoordinator:
    def __init__(
        self,
        config: Config,
        working_dir: str,
        work_history: Optional[WorkHistory] = None,
        *,
        interactive: bool = True,
    ):
        self.config = config
        self.working_dir = working_dir
        self.agents: dict[ModelRole, ModelAgent] = {}
        self._session_reasoning_effort: Optional[str] = None
        self._session_role_reasoning_efforts: dict[str, str] = {}
        self.tool_registry = ToolRegistry(auto_approve=config.auto_approve, interactive=interactive)
        for tool in get_default_tools():
            self.tool_registry.register(tool)
        self._setup_agents()
        self.reset_context(work_history)

    def reset_context(self, work_history: Optional[WorkHistory]):
        self.work_history = work_history
        self.start_time = 0
        self._workspace_context = ""
        self._smart_context = None
        self.loaded_instruction_files: list[str] = []
        self.phase = "idle"
        self.last_result_displayed = False
        self._last_streamed = False
        self._last_delegate: Optional[Any] = None
        self._own_error: Optional[str] = None
        self._call_error: Optional[str] = None
        # 切换/恢复/清空会话时隔离旧检查点、读快照、落盘临时目录与任务清单
        self.tool_registry.checkpoints.clear()
        self.tool_registry._read_snapshots.clear()
        self.tool_registry.cleanup_spill_dir()
        self.tool_registry.reset_todo()

    @property
    def last_error(self) -> Optional[str]:
        """无损透传当前委派协作者或简单路径自身的原始错误，避免重复维护与覆盖。"""
        if self._last_delegate is not None:
            return getattr(self._last_delegate, "last_error", None)
        return self._own_error

    @staticmethod
    async def _close_clients(clients: list[Any]) -> None:
        """安全关闭一批客户端，兼容测试中的 mock 对象。"""
        for client in clients:
            close_fn = getattr(client, "aclose", None)
            if not callable(close_fn):
                continue
            try:
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                pass

    async def aclose(self) -> None:
        """关闭当前全部模型客户端、后台命令与工具落盘资源。"""
        await self._close_clients([agent.client for agent in self.agents.values()])
        await self.tool_registry.aclose()

    def reload_agents(self):
        """根据当前配置就地重建模型客户端，并异步释放旧连接池。"""
        old_clients = [agent.client for agent in self.agents.values()]
        self.agents.clear()
        self._setup_agents()
        if old_clients:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._close_clients(old_clients))
            except RuntimeError:
                pass
    
    def apply_reasoning_overrides(
        self,
        session_effort: Optional[str],
        role_efforts: Optional[dict[str, str]] = None,
    ) -> None:
        """同步会话级统一与单角色思考强度覆盖到所有已加载客户端。"""
        self._session_reasoning_effort = session_effort
        self._session_role_reasoning_efforts = dict(role_efforts or {})
        for role, agent in self.agents.items():
            setter = getattr(agent.client, "set_reasoning_effort", None)
            if not callable(setter):
                continue
            resolved = self.config.resolve_role_reasoning_state(
                role.value,
                session_effort=self._session_reasoning_effort,
                session_role_efforts=self._session_role_reasoning_efforts,
            )
            setter(resolved["effective_effort"])

    def _setup_agents(self):
        for role in ModelRole:
            api_key, base_url, model_name, provider, max_tokens = self.config.get_role_config(role.value)
            
            if api_key and base_url and model_name:
                resolved = self.config.resolve_role_reasoning_state(
                    role.value,
                    session_effort=self._session_reasoning_effort,
                    session_role_efforts=self._session_role_reasoning_efforts,
                )
                client = create_client(
                    api_key=api_key,
                    base_url=base_url,
                    model_name=model_name,
                    provider=provider,
                    request_timeout=self.config.get_role_timeout(role.value),
                    api_version=self.config.get_role_api_version(role.value),
                    reasoning_profile=self.config.get_role_reasoning_profile(role.value),
                    reasoning_effort=resolved["effective_effort"],
                    reasoning_fallback_effort=None,
                )
                self.agents[role] = ModelAgent(
                    role=role,
                    model_name=model_name,
                    client=client,
                    max_tokens=max_tokens,
                    description=self.config.get_role_description(role.value),
                )

    async def _analyze_request(self, text: str, memory_context: str = "") -> RoutingResult:
        """使用 Fast 或 Pro 静默分析请求复杂度、领域、意图与建议策略。"""
        routing_agent = self._get_agent_with_fallback([ModelRole.FAST, ModelRole.PRO])
        
        if not routing_agent:
            return RoutingResult(TaskComplexity.SIMPLE, "coding", "new", "无可用路由模型", "single")
        
        hint_parts = []
        if self._workspace_context:
            hint_parts.append(f"工作区摘要:\n{self._workspace_context[:400]}")
        if memory_context:
            hint_parts.append(f"近期对话摘要:\n{memory_context[:600]}")
        context_hint = "\n\n".join(hint_parts) if hint_parts else "无额外上下文"

        prompt = ROUTING_PROMPT.format(user_input=text, context_hint=context_hint)
        messages = [Message(role=Role.USER, content=prompt)]
        
        try:
            with use_reasoning_effort_override("off"):
                response = await self._call_agent(
                    routing_agent, messages, max_tokens=300, use_live_stream=False
                )

                json_match = _extract_json(response)

                # Fast 未输出合法 JSON 时，如已配置 Pro 则回退重试一次
                if not json_match and routing_agent.role == ModelRole.FAST and ModelRole.PRO in self.agents:
                    console.print("[dim]Fast模型分析失败，尝试使用Pro模型...[/dim]")
                    pro_agent = self.agents[ModelRole.PRO]
                    response = await self._call_agent(
                        pro_agent, messages, max_tokens=300, use_live_stream=False
                    )
                    json_match = _extract_json(response)

            if json_match:
                result = json.loads(json_match)
                if not isinstance(result, dict):
                    raise ValueError("routing result is not an object")
                complexity_str = str(result.get("complexity") or "simple").strip().lower()
                domain = str(result.get("domain") or "coding").strip().lower()
                intent = str(result.get("intent") or "new").strip().lower()
                raw_strategy = str(result.get("strategy") or "").strip().lower()
                reason = str(result.get("reason") or "")
                
                try:
                    complexity = TaskComplexity(complexity_str)
                except ValueError:
                    complexity = TaskComplexity.SIMPLE

                if raw_strategy in ("single", "leader", "parallel"):
                    strategy = raw_strategy
                else:
                    strategy = "single" if complexity == TaskComplexity.SIMPLE else "leader"
                
                console.print(
                    f"[dim]路由分析: {escape(complexity_str)} / {escape(domain)} / "
                    f"{escape(intent)} -> {escape(strategy)} - {escape(reason)}[/dim]"
                )
                return RoutingResult(complexity, domain, intent, reason, strategy)
        except Exception as e:
            console.print(f"路由分析失败: {e}", style="yellow", markup=False)

        if len(text.strip()) > 80 and len(self.agents) >= 2:
            return RoutingResult(
                TaskComplexity.MODERATE, "coding", "auto",
                "路由分析失败（降级为 Leader 模式）", "leader",
            )
        return RoutingResult(TaskComplexity.SIMPLE, "coding", "new", "路由分析失败", "single")
    
    async def collaborate(
        self,
        user_request: str,
        memory_context: str = "",
        *,
        parallel: bool = False,
        memory: Optional[Any] = None,
        recent_messages: Optional[list[Message]] = None,
        max_turns: Optional[int] = None,
        interactive: Optional[bool] = None,
    ) -> str:
        raw_max_turns = self.config.max_turns if max_turns is None else max_turns
        eff_interactive = is_interactive_terminal() if interactive is None else bool(interactive)
        stats.reset_stats()
        self.start_time = time.time()
        self.last_result_displayed = False
        self._last_delegate = None
        self._own_error = None
        self.phase = "parallel" if parallel else "quick_routing"
        self.tool_registry.begin_turn(user_request[:60])

        ui.print_thinking("扫描工作区...")
        await self._scan_workspace()
        ui.clear_thinking()

        shared_context = self._workspace_context
        if memory_context:
            shared_context += "\n\n## 对话记忆\n" + memory_context

        if parallel:
            domain = _infer_parallel_domain(user_request)
            ui.print_phase("并行协作", f"强制并行模式 ({domain})")
            collaborator = ParallelCollaborator(
                agents=self.agents,
                tool_registry=self.tool_registry,
                working_dir=self.working_dir,
                domain=domain,
                max_tokens=self.config.max_tokens,
                temperature=self.config.temperature,
                work_history=self.work_history,
                memory=memory,
                max_turns=raw_max_turns,
                interactive=eff_interactive,
            )
            self._last_delegate = collaborator
            result = await collaborator.execute(user_request, shared_context)
            self.last_result_displayed = collaborator.last_result_displayed
            return result

        ui.print_thinking("分析任务复杂度与策略...")
        routing = await self._analyze_request(user_request, memory_context=memory_context)
        strategy = routing.strategy or ("single" if routing.complexity == TaskComplexity.SIMPLE else "leader")

        if strategy == "parallel":
            self.phase = "parallel"
            ui.print_phase("并行协作", f"分流至 Parallel 模式 ({routing.domain})")
            collaborator = ParallelCollaborator(
                agents=self.agents,
                tool_registry=self.tool_registry,
                working_dir=self.working_dir,
                domain=routing.domain,
                max_tokens=self.config.max_tokens,
                temperature=self.config.temperature,
                work_history=self.work_history,
                memory=memory,
                max_turns=raw_max_turns,
                interactive=eff_interactive,
            )
            self._last_delegate = collaborator
            result = await collaborator.execute(user_request, shared_context)
            self.last_result_displayed = collaborator.last_result_displayed
            return result

        # 简单任务路径：单模型快速响应（轻量摘要 + 按需调用工具读取文件）
        if strategy == "single":
            self.phase = "single"
            ui.print_thinking(f"分流至单模型快速响应 ({routing.domain})")
            result = await self._quick_response(
                user_request,
                memory_context,
                recent_messages=recent_messages,
                memory=memory,
                max_turns=raw_max_turns,
                interactive=eff_interactive,
            )
            return result

        self.phase = "leader"
        complexity_desc = "中等" if routing.complexity == TaskComplexity.MODERATE else "复杂"
        ui.print_thinking(f"分流至 Leader 模式（{complexity_desc} / {routing.domain}）")

        # 自动模式下默认优先选 Opus 作为 Leader，不可用时按顺序回退
        leader_agent = self._get_agent_with_fallback([ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO])
        leader_role = leader_agent.role if leader_agent else ModelRole.OPUS

        collaborator = LeaderCollaborator(
            agents=self.agents,
            tool_registry=self.tool_registry,
            working_dir=self.working_dir,
            leader_role=leader_role,
            max_tokens=self.config.max_tokens,
            temperature=self.config.temperature,
            work_history=self.work_history,
            memory=memory,
            max_steps=raw_max_turns,
            interactive=eff_interactive,
        )
        self._last_delegate = collaborator

        return await collaborator.execute(
            user_request,
            shared_context,
            domain=routing.domain,
            intent=routing.intent,
            complexity=routing.complexity.value,
        )
    
    def _get_agent_with_fallback(self, preferred_roles: list[ModelRole]) -> Optional[ModelAgent]:
        """按优先级返回第一个可用的模型代理。"""
        for role in preferred_roles:
            if role in self.agents:
                return self.agents[role]
        
        # 均不可用时退回任意已配置代理
        if self.agents:
            return next(iter(self.agents.values()))
        return None

    async def _quick_response(
        self,
        question: str,
        memory_context: str = "",
        *,
        recent_messages: Optional[list[Message]] = None,
        memory: Optional[Any] = None,
        max_turns: Optional[int] = None,
        interactive: Optional[bool] = None,
    ) -> str:
        self._last_delegate = None
        self._own_error = None
        # 简单任务优先顺序：Fast（轻量）-> Pro（均衡）-> Sonnet（强编码）-> Opus（旗舰）
        agent = self._get_agent_with_fallback([ModelRole.FAST, ModelRole.PRO, ModelRole.SONNET, ModelRole.OPUS])

        if not agent:
            self._own_error = "没有可用的模型来回答问题"
            return self._own_error

        lightweight_context = self._workspace_context or f"工作目录: {self.working_dir}"
        history_msgs = _select_recent_messages(recent_messages)
        memory_block = "" if history_msgs else memory_context

        system_prompt = build_main_system_prompt(
            self.working_dir,
            get_shell_syntax_rules(),
            codebase_context=lightweight_context,
            memory_context=memory_block,
        )
        
        messages = [Message(role=Role.SYSTEM, content=system_prompt)]
        messages.extend(history_msgs)
        messages.append(Message(role=Role.USER, content=question))
        
        tools = self.tool_registry.get_all_definitions()
        
        eff_interactive = is_interactive_terminal() if interactive is None else bool(interactive)
        raw_max_turns = self.config.max_turns if max_turns is None else max_turns
        max_limit = resolve_max_turns(raw_max_turns, interactive=eff_interactive)
        loop_detector = LoopDetector()
        pending_nudge: Optional[str] = None
        wrapping_up = False
        step = 0
        had_successful_tool = False
        last_reply_text = ""
        mutated_code_files: list[str] = []
        code_mutated_since_last_cmd = False
        verification_nudged = False
        mutating_tools = frozenset({
            "write_file", "edit_file", "delete_file", "move_file", "copy_file", "create_directory",
        })

        while max_limit is None or step < max_limit:
            step += 1
            request_tools = [] if wrapping_up else tools
            if pending_nudge:
                request_messages = list(messages) + [Message(role=Role.USER, content=pending_nudge)]
                pending_nudge = None
            else:
                request_messages = messages

            response = await self._call_agent_with_tools(agent, request_messages, request_tools)
            if self._call_error:
                self._own_error = f"模型 {agent.role.value} 调用出错：{self._call_error}"
                return response.content or self._own_error
            if not (response.tool_calls or (response.content or "").strip()):
                if had_successful_tool or last_reply_text:
                    return last_reply_text or "已完成工具执行。"
                self._own_error = "模型返回了空响应，请重试。"
                return self._own_error
            messages.append(response)
            if response.content and response.content.strip():
                last_reply_text = response.content

            if wrapping_up or not response.tool_calls:
                final = response.content or ""
                if (
                    not wrapping_up
                    and not response.tool_calls
                    and final.strip()
                    and self.config.verify_after_edit
                    and not verification_nudged
                    and code_mutated_since_last_cmd
                    and not self.tool_registry.plan_mode
                    and (max_limit is None or step < max_limit)
                ):
                    verification_nudged = True
                    pending_nudge = build_verify_after_edit_nudge(mutated_code_files)
                    continue
                if self._last_streamed and final:
                    self.last_result_displayed = True
                return final

            any_succeeded = False
            any_mutated = False
            results = await self.tool_registry.execute_batch(
                response.tool_calls, self.working_dir, role=agent.role.value
            )
            for tool_call, result in zip(response.tool_calls, results):
                if result.success:
                    any_succeeded = True
                    had_successful_tool = True
                    if tool_call.name in mutating_tools:
                        any_mutated = True
                    args = tool_call.arguments if isinstance(tool_call.arguments, dict) else {}
                    path = args.get("file_path") or args.get("path") or args.get("destination", "")
                    meta = result.metadata if isinstance(result.metadata, dict) else {}
                    is_created = bool(meta.get("created", True))
                    actual_target = str(meta.get("target_path") or path)
                    if tool_call.name == "write_file":
                        if path and is_code_file(path):
                            mutated_code_files.append(path)
                            code_mutated_since_last_cmd = True
                        if is_created:
                            if self.work_history:
                                self.work_history.add_file_created(path)
                            if memory is not None and hasattr(memory, "files_created") and path and path not in memory.files_created:
                                memory.files_created.append(path)
                        else:
                            if self.work_history:
                                self.work_history.add_file_modified(path)
                            if memory is not None and hasattr(memory, "files_modified") and path and path not in memory.files_modified:
                                memory.files_modified.append(path)
                    elif tool_call.name == "edit_file":
                        if path and is_code_file(path):
                            mutated_code_files.append(path)
                            code_mutated_since_last_cmd = True
                        if self.work_history:
                            self.work_history.add_file_modified(path)
                        if memory is not None and hasattr(memory, "files_modified") and path and path not in memory.files_modified:
                            memory.files_modified.append(path)
                    elif tool_call.name == "delete_file" and self.work_history:
                        self.work_history.add_file_deleted(path)
                    elif tool_call.name in ("move_file", "copy_file") and self.work_history:
                        if actual_target and is_code_file(actual_target):
                            mutated_code_files.append(actual_target)
                            code_mutated_since_last_cmd = True
                        if is_created:
                            self.work_history.add_file_created(actual_target)
                        else:
                            self.work_history.add_file_modified(actual_target)
                        if tool_call.name == "move_file":
                            src = str(args.get("source") or "")
                            if src:
                                self.work_history.add_file_deleted(src)
                    elif tool_call.name == "run_command":
                        code_mutated_since_last_cmd = False
                        if self.work_history:
                            self.work_history.add_command(args.get("command", ""))
                messages.append(result.to_message(tool_call.id))

            action, reason = loop_detector.record_turn(
                response.tool_calls,
                any_succeeded=any_succeeded,
                any_mutated=any_mutated,
            )
            if action == "warn":
                console.print(f"[yellow]检测到疑似循环/停滞，已提示模型调整策略：{reason}[/yellow]")
                pending_nudge = build_loop_warning_message(reason, allow_ask_user=False)
            elif action == "halt":
                if eff_interactive:
                    s = stats.get_stats()
                    stats_summary = (
                        f"调用 {s.total_calls} 次 | Tokens: {s.format_total_tokens()}"
                        if s.total_calls > 0
                        else ""
                    )
                    choice, guidance = await ui.prompt_loop_intervention(
                        agent.role.value, step, reason, stats_summary=stats_summary
                    )
                    loop_detector.reset_after_user_guidance()
                    if choice == "continue":
                        pending_nudge = "请换一种思路或工具继续推进，避免重复刚才的操作。"
                    elif choice == "guide":
                        messages.append(Message(role=Role.USER, content=guidance))
                    elif choice == "finish":
                        wrapping_up = True
                        pending_nudge = (
                            "请停止继续调用工具，直接用文字总结当前已完成内容、发现的问题与后续建议。"
                        )
                    else:
                        err = f"检测到循环或停滞（{reason}），用户已中止任务。"
                        self._own_error = err
                        return err
                else:
                    err = f"检测到循环或停滞（{reason}），已自动停止。"
                    self._own_error = err
                    return err

        err = f"已达到最大轮数 ({max_limit})，任务可能未完成。"
        self._own_error = err
        return err
    
    async def _scan_workspace(self) -> str:
        try:
            self._smart_context = get_smart_context(
                root_path=Path(self.working_dir),
                work_history=self.work_history,
            )
            self._workspace_context = self._smart_context.get_lightweight_context()
            instructions, loaded_files = load_project_instructions(Path(self.working_dir))
            self.loaded_instruction_files = loaded_files
            if instructions:
                self._workspace_context += "\n\n" + instructions
            return self._workspace_context
        except Exception as e:
            console.print(f"扫描工作区失败: {e}", style="yellow", markup=False)
            result = await self.tool_registry.execute(
                ToolCall("scan", "list_directory", {"path": "."}), self.working_dir, role="system"
            )
            if result.success:
                self._workspace_context = result.output[:2000]
                return self._workspace_context
        return ""
    
    async def _call_agent_with_tools(
        self, agent: ModelAgent, messages: list[Message], tools: list[ToolDefinition]
    ) -> Message:
        stats.record_call(role=agent.role.value)
        self._last_streamed = False
        self._call_error = None
        try:
            with ui.create_live_session() as session:
                def on_content(c: str):
                    if c:
                        self._last_streamed = True
                    session.update_content(c)

                response = await agent.client.chat_stream(
                    messages=messages,
                    tools=tools,
                    max_tokens=agent.max_tokens or self.config.max_tokens,
                    temperature=self.config.temperature,
                    on_content=on_content,
                    on_thinking=lambda t: session.update_thinking(t),
                    on_tool_update=session.update_tool,
                )
            stats.record_usage(agent.role.value, getattr(response, "usage", None))
            return response
        except Exception as e:
            self._call_error = str(e)
            console.print(f"模型 {agent.role.value} 调用出错：{e}", style="red", markup=False)
            return Message(role=Role.ASSISTANT, content=f"Error: {e}")
    
    async def _call_agent(
        self,
        agent: ModelAgent,
        messages: list[Message],
        max_tokens: int = None,
        *,
        use_live_stream: bool = True,
    ) -> str:
        tokens = max_tokens or agent.max_tokens or self.config.max_tokens
        stats.record_call(role=agent.role.value)
        
        try:
            if use_live_stream:
                with ui.create_live_session() as session:
                    response = await agent.client.chat_stream(
                        messages=messages,
                        tools=[],
                        max_tokens=tokens,
                        temperature=self.config.temperature,
                        on_content=lambda c: session.update_content(c),
                        on_thinking=lambda t: session.update_thinking(t),
                    )
            else:
                response = await agent.client.chat_stream(
                    messages=messages,
                    tools=[],
                    max_tokens=tokens,
                    temperature=self.config.temperature,
                )
            stats.record_usage(agent.role.value, getattr(response, "usage", None))
            return response.content or ""
            
        except Exception as e:
            console.print(f"模型 {agent.role.value} 调用出错：{e}", style="red", markup=False)
            return f"Error: {e}"
    
    def get_status(self) -> dict:
        return {
            "phase": self.phase,
            "elapsed_time": time.time() - self.start_time if self.start_time else 0,
            "agents": [
                {
                    "role": a.role.value,
                    "model": a.model_name,
                }
                for a in self.agents.values()
            ],
        }
