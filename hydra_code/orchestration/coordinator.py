"""Route requests to a single model or a leader, or run parallel collaboration."""

import json
import re
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

from rich.markup import escape

from .roles import ModelRole
from .parallel import ParallelCollaborator
from .leader import LeaderCollaborator
from ..clients import BaseClient, Message, Role, ToolCall, ToolDefinition, create_client
from ..codebase import WorkHistory, get_smart_context
from ..config import Config
from ..tools import ToolRegistry, get_default_tools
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


ROUTING_PROMPT = """你是 Fast 模型，负责判断用户请求的复杂度和任务类型：

用户请求: {user_input}

- complexity:
  - simple: 简单任务（问答、单个文件、小游戏等）
  - moderate: 中等任务（多步修改、小型功能开发）
  - complex: 复杂任务（大型项目、架构设计、全栈开发）

- domain:
  - coding: 编程任务（代码、软件、工具、Debug）
  - content: 内容创作（文章、报告、策划、翻译、分析）
  - general: 通用问题（逻辑推理、常识问答）

- intent:
  - new: 从头创建新项目/新文件/新内容 (Greenfield)
  - modify: 修改/更新/重构现有内容 (Brownfield, e.g. "update readme", "fix bug")
  - qa: 纯问答/解释

仅输出一行合法JSON，禁止任何解释、问候语或Markdown代码块。必须直接以{{开头，以}}结尾：
{{"complexity": "simple/moderate/complex", "domain": "coding/content/general", "intent": "new/modify/qa", "reason": "理由"}}
"""


@dataclass
class RoutingResult:
    complexity: TaskComplexity
    domain: str
    intent: str
    reason: str


def _extract_json(text: str) -> Optional[str]:
    if not text:
        return None
    tagged_blocks: list[str] = []
    plain_blocks: list[str] = []
    for m in re.finditer(r'```(json)?\s*([\s\S]*?)\s*```', text, re.IGNORECASE):
        candidate = m.group(2).strip()
        if m.group(1):
            tagged_blocks.append(candidate)
        else:
            plain_blocks.append(candidate)
    for candidate in tagged_blocks + plain_blocks:
        if not candidate:
            continue
        try:
            if isinstance(json.loads(candidate), dict):
                return candidate
        except json.JSONDecodeError:
            continue

    in_string = False
    escape_next = False
    depth = 0
    start = -1
    for i, c in enumerate(text):
        if in_string:
            if escape_next:
                escape_next = False
            elif c == '\\':
                escape_next = True
            elif c == '"':
                in_string = False
            continue
        if depth > 0 and c == '"':
            in_string = True
        elif c == '{':
            if depth == 0:
                start = i
            depth += 1
        elif c == '}' and depth > 0:
            depth -= 1
            if depth == 0 and start >= 0:
                candidate = text[start:i + 1]
                try:
                    if isinstance(json.loads(candidate), dict):
                        return candidate
                except json.JSONDecodeError:
                    pass
                start = -1
    return None


class DynamicCoordinator:
    def __init__(self, config: Config, working_dir: str, work_history: Optional[WorkHistory] = None):
        self.config = config
        self.working_dir = working_dir
        self.agents: dict[ModelRole, ModelAgent] = {}
        self.tool_registry = ToolRegistry(auto_approve=config.auto_approve)
        for tool in get_default_tools():
            self.tool_registry.register(tool)
        self._setup_agents()
        self.reset_context(work_history)

    def reset_context(self, work_history: Optional[WorkHistory]):
        self.work_history = work_history
        self.start_time = 0
        self._workspace_context = ""
        self._smart_context = None
        self.phase = "idle"
        self.last_result_displayed = False
        self._last_streamed = False

    def reload_agents(self):
        """Rebuild model clients from the current config, keeping session state."""
        self.agents.clear()
        self._setup_agents()
    
    def _setup_agents(self):
        for role in ModelRole:
            api_key, base_url, model_name, provider, max_tokens = self.config.get_role_config(role.value)
            
            if api_key and base_url and model_name:
                client = create_client(
                    api_key=api_key,
                    base_url=base_url,
                    model_name=model_name,
                    provider=provider,
                )
                self.agents[role] = ModelAgent(
                    role=role,
                    model_name=model_name,
                    client=client,
                    max_tokens=max_tokens,
                )

    async def _analyze_request(self, text: str) -> RoutingResult:
        """Analyze user request complexity and intent using Fast or Pro."""
        routing_agent = self._get_agent_with_fallback([ModelRole.FAST, ModelRole.PRO])
        
        if not routing_agent:
            return RoutingResult(TaskComplexity.SIMPLE, "coding", "new", "No routing agent")
        
        prompt = ROUTING_PROMPT.format(user_input=text)
        messages = [Message(role=Role.USER, content=prompt)]
        
        try:
            response = await self._call_agent(routing_agent, messages, max_tokens=300)

            json_match = _extract_json(response)

            # If Fast fails to output JSON, try Pro if available
            if not json_match and routing_agent.role == ModelRole.FAST and ModelRole.PRO in self.agents:
                console.print("[dim]Fast模型分析失败，尝试使用Pro模型...[/dim]")
                pro_agent = self.agents[ModelRole.PRO]
                response = await self._call_agent(pro_agent, messages, max_tokens=300)
                json_match = _extract_json(response)

            if json_match:
                result = json.loads(json_match)
                if not isinstance(result, dict):
                    raise ValueError("routing result is not an object")
                complexity_str = str(result.get("complexity") or "simple").strip().lower()
                domain = str(result.get("domain") or "coding").strip().lower()
                intent = str(result.get("intent") or "new").strip().lower()
                reason = str(result.get("reason") or "")
                
                console.print(f"[dim]路由分析: {escape(complexity_str)} / {escape(domain)} / {escape(intent)} - {escape(reason)}[/dim]")
                
                try:
                    complexity = TaskComplexity(complexity_str)
                except ValueError:
                    complexity = TaskComplexity.SIMPLE
                    
                return RoutingResult(complexity, domain, intent, reason)
        except Exception as e:
            console.print(f"路由分析失败: {e}", style="yellow", markup=False)
            
        return RoutingResult(TaskComplexity.SIMPLE, "coding", "new", "Analysis failed")
    
    async def collaborate(
        self,
        user_request: str,
        memory_context: str = "",
        *,
        parallel: bool = False,
    ) -> str:
        stats.reset_stats()
        self.start_time = time.time()
        self.last_result_displayed = False
        self.phase = "parallel" if parallel else "quick_routing"
        self.tool_registry.begin_turn()

        ui.print_thinking("扫描工作区...")
        await self._scan_workspace()
        ui.clear_thinking()

        shared_context = self._workspace_context
        if memory_context:
            shared_context += "\n\n## 对话记忆\n" + memory_context

        if parallel:
            ui.print_phase("启动协作", "强制并行模式 (无 Leader)")
            collaborator = ParallelCollaborator(
                agents=self.agents,
                tool_registry=self.tool_registry,
                working_dir=self.working_dir,
                domain="coding",
                max_tokens=self.config.max_tokens,
                temperature=self.config.temperature,
            )
            result = await collaborator.execute(user_request, shared_context)
            self._show_stats()
            return result

        ui.print_phase("分析请求", "正在分析任务复杂度...")
        routing = await self._analyze_request(user_request)
        
        # Simple Path -> Single Model
        if routing.complexity == TaskComplexity.SIMPLE:
            self.phase = "single"
            ui.print_phase("快速响应", f"检测到简单任务 ({routing.domain})")
            result = await self._quick_response(user_request, memory_context)
            self._show_stats()
            return result
        
        self.phase = "leader"
        complexity_desc = "中等" if routing.complexity == TaskComplexity.MODERATE else "复杂"
        ui.print_phase("启动协作", f"检测到{complexity_desc}任务 ({routing.domain})，启动 Leader 协作模式")
        
        # Default to Opus as leader for auto mode, fallback to others
        leader_agent = self._get_agent_with_fallback([ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO])
        leader_role = leader_agent.role if leader_agent else ModelRole.OPUS
        
        collaborator = LeaderCollaborator(
            agents=self.agents,
            tool_registry=self.tool_registry,
            working_dir=self.working_dir,
            leader_role=leader_role,
            max_tokens=self.config.max_tokens,
            temperature=self.config.temperature,
        )
        
        result = await collaborator.execute(
            user_request, 
            shared_context, 
            domain=routing.domain,
            intent=routing.intent,
            complexity=routing.complexity.value
        )
        self._show_stats()
        return result
    
    def _show_stats(self):
        s = stats.get_stats()
        if s.total_calls > 0:
            ui.print_stats({
                "API调用次数": s.total_calls,
                "按角色": ", ".join(f"{k}: {v}次" for k, v in s.calls_by_role.items()),
            })
    
    def _get_agent_with_fallback(self, preferred_roles: list[ModelRole]) -> Optional[ModelAgent]:
        """Get the first available agent from a list of preferred roles."""
        for role in preferred_roles:
            if role in self.agents:
                return self.agents[role]
        
        # Fallback to any available agent
        if self.agents:
            return next(iter(self.agents.values()))
        return None

    async def _quick_response(self, question: str, memory_context: str = "") -> str:
        # Simple task priority: Fast (Speed) -> Sonnet (Balance) -> Opus (Power)
        agent = self._get_agent_with_fallback([ModelRole.FAST, ModelRole.SONNET, ModelRole.OPUS])

        if not agent:
            return "没有可用的模型来回答问题"

        context = self._get_project_context()

        system_prompt = f"""你是一个AI代码助手，可以帮助用户完成软件工程任务。

你可以使用以下工具：
- read_file: 读取文件内容
- write_file: 写入文件
- edit_file: 编辑文件
- list_directory: 列出目录
- search_files: 搜索文件
- run_command: 执行命令
- search_code: 搜索代码
- fetch_url: 读取网页内容

当前工作目录: {self.working_dir}

{context}

{memory_context}
"""
        
        messages = [
            Message(role=Role.SYSTEM, content=system_prompt),
            Message(role=Role.USER, content=question)
        ]
        
        tools = self.tool_registry.get_all_definitions()
        
        max_iterations = 10
        for _ in range(max_iterations):
            response = await self._call_agent_with_tools(agent, messages, tools)
            messages.append(response)
            
            if not response.tool_calls:
                final = response.content or ""
                if self._last_streamed and final and not final.startswith("Error:"):
                    self.last_result_displayed = True
                return final
            
            for tool_call in response.tool_calls:
                result = await self.tool_registry.execute(
                    tool_call, self.working_dir, role=agent.role.value
                )
                if result.success and self.work_history:
                    args = tool_call.arguments
                    path = args.get("file_path") or args.get("path", "")
                    if tool_call.name == "write_file":
                        self.work_history.add_file_created(path)
                    elif tool_call.name == "edit_file":
                        self.work_history.add_file_modified(path)
                messages.append(result.to_message(tool_call.id))

        return "已达到最大迭代次数"
    
    async def _scan_workspace(self) -> str:
        try:
            self._smart_context = get_smart_context(
                root_path=Path(self.working_dir),
                work_history=self.work_history,
            )
            self._workspace_context = self._smart_context.get_lightweight_context()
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
    
    def _get_project_context(self) -> str:
        if self._smart_context:
            return self._smart_context.get_full_context(max_size=60000)
        
        context_parts = []
        context_parts.append(f"工作目录: {self.working_dir}")
        
        if self._workspace_context:
            context_parts.append(f"\n## 目录结构\n```\n{self._workspace_context}\n```")
        
        if self.work_history:
            history_summary = self.work_history.get_summary()
            if history_summary:
                context_parts.append(f"\n## 工作历史\n{history_summary}")
        
        return "\n".join(context_parts)
    
    async def _call_agent_with_tools(
        self, agent: ModelAgent, messages: list[Message], tools: list[ToolDefinition]
    ) -> Message:
        stats.record_call(role=agent.role.value)
        self._last_streamed = False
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
            return response
        except Exception as e:
            console.print(f"Agent {agent.role.value} error: {e}", style="red", markup=False)
            return Message(role=Role.ASSISTANT, content=f"Error: {e}")
    
    async def _call_agent(self, agent: ModelAgent, messages: list[Message], max_tokens: int = None) -> str:
        tokens = max_tokens or agent.max_tokens or self.config.max_tokens
        stats.record_call(role=agent.role.value)
        
        try:
            with ui.create_live_session() as session:
                response = await agent.client.chat_stream(
                    messages=messages,
                    tools=[],
                    max_tokens=tokens,
                    temperature=self.config.temperature,
                    on_content=lambda c: session.update_content(c),
                    on_thinking=lambda t: session.update_thinking(t),
                )
            
            return response.content or ""
            
        except Exception as e:
            console.print(f"Agent {agent.role.value} error: {e}", style="red", markup=False)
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
