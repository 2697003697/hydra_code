"""
面向多模块批处理的并行协作模式。
流程：架构设计 → 冲突自动拆批与并行实现 → 失败修复 → 整合与完成报告。
"""

import asyncio
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional
from enum import Enum

from rich.markup import escape

from .leader import (
    LEADER_CONTEXT_GUARD_CHARS,
    LEADER_KEEP_RECENT_MSGS,
    LEADER_TOOL_KEEP_CHARS,
    LEADER_TOOL_TRUNCATE_AT,
    RunRecord,
    _append_unique,
    _estimate_message_chars,
    _format_run_ledger,
    _norm_rel_path,
    _normalize_target_files,
    _paths_conflict,
)
from .loop_guard import (
    LoopDetector,
    build_loop_warning_message,
    is_interactive_terminal,
    resolve_max_turns,
)
from .roles import ModelRole, ROLE_PROFILES
from .state import CollaborationState
from ..prompts import build_parallel_worker_system_prompt
from ..tools.command_tools import get_shell_syntax_rules
from .utils import clip_head_tail, extract_json as _extract_json, fit_model_request, is_within_target_files
from ..config import DEFAULT_CONTEXT_WINDOW
from ..clients import Message, Role, ToolCall, ToolDefinition
from ..codebase.encoding import decode_preview
from ..codebase.ignore import is_binary_file
from ..tools import READ_ONLY_TOOLS, ToolRegistry, ToolResult
from ..tools.base import _is_sensitive_file_path, is_readonly_command
from .. import stats
from ..todo import TodoList, TaskStatus as TodoStatus
from ..ui import console, ui

MAX_HELP_CALLS_PER_MODULE = 2
MAX_HELPER_STEPS = 4
_WRITE_GUARD_TOOLS = frozenset({
    "write_file", "edit_file", "delete_file", "move_file", "copy_file", "create_directory",
})
_COLLAB_TOOL_NAMES = frozenset({"share_discovery", "request_help"})


class TaskStatus(Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class ParallelTask:
    id: str
    description: str
    role: ModelRole
    status: TaskStatus = TaskStatus.PENDING
    result: str = ""
    code_output: str = ""
    issues: list[str] = field(default_factory=list)
    record: Optional[RunRecord] = None


@dataclass
class ModuleSpec:
    name: str
    description: str
    interface: str
    role: ModelRole
    target_files: list[str] = field(default_factory=list)


@dataclass
class ArchitecturePlan:
    modules: list[ModuleSpec]
    interfaces: dict[str, str]
    execution_order: list[list[str]]
    tech_stack: str = ""
    domain: str = "coding"


class ParallelCollaborator:
    """设计、并行执行并整合模块计划。"""

    DEFAULT_MODULE_STEPS = 15
    DEFAULT_REPAIR_STEPS = 15
    MAX_INTEGRATION_STEPS = 30
    
    def __init__(
        self,
        agents: dict[ModelRole, Any],
        tool_registry: ToolRegistry,
        working_dir: str,
        domain: str = "coding",
        max_tokens: int = 4096,
        temperature: float = 0.0,
        work_history: Any = None,
        memory: Any = None,
        max_turns: Optional[int] = None,
        interactive: Optional[bool] = None,
    ):
        self.agents = agents
        self.tool_registry = tool_registry
        self.working_dir = working_dir
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.work_history = work_history
        self.memory = memory
        self.interactive = is_interactive_terminal() if interactive is None else bool(interactive)
        self._raw_max_turns = max_turns or 0
        self.max_turns: Optional[int] = resolve_max_turns(self._raw_max_turns, interactive=self.interactive)
        self.tasks: dict[str, ParallelTask] = {}
        self.architecture: Optional[ArchitecturePlan] = None
        self.domain = domain
        self.todo_list = TodoList(title="架构计划")
        self.state: CollaborationState
        self._design_error: str = ""
        self.last_result_displayed: bool = False
        self._last_streamed: bool = False
        self.last_error: Optional[str] = None

    def _stage_max_iterations(self, default_limit: int) -> int:
        if self._raw_max_turns > 0 and self.max_turns is not None:
            return self.max_turns
        if self.max_turns is not None:
            return min(default_limit, self.max_turns)
        return default_limit

    def _pick_agent(self, preferred: tuple[ModelRole, ...]) -> Optional[Any]:
        """按优先级返回第一个可用的模型代理。"""
        for role in preferred:
            if role in self.agents:
                return self.agents[role]
        if self.agents:
            return next(iter(self.agents.values()))
        return None

    def _update_todo_item(self, module_name: str, status: TaskStatus, *, emit: bool = True):
        """更新任务列表中的模块状态并同步推送。"""
        updated = self.todo_list.update_task(module_name, TodoStatus(status.value))
        if updated and emit:
            ui.print_todo_list(self.todo_list)

    def _available_role(self, preferred: ModelRole) -> ModelRole:
        """首选角色可用时直接返回，否则按优先级替补为可用角色。"""
        if preferred in self.agents or not self.agents:
            return preferred
        for role in (ModelRole.PRO, ModelRole.SONNET, ModelRole.OPUS, ModelRole.FAST):
            if role in self.agents:
                console.print(f"[dim]{preferred.value} 未配置，改用 {role.value}[/dim]")
                return role
        return preferred

    def _format_available_roles(self) -> str:
        """格式化当前可用角色及其能力梯队画像，供架构规划器合理分工。"""
        if not self.agents:
            return "无"
        lines = []
        for role in (ModelRole.FAST, ModelRole.PRO, ModelRole.SONNET, ModelRole.OPUS):
            agent = self.agents.get(role)
            if not agent:
                continue
            model_name = getattr(agent, "model_name", role.value)
            profile = ROLE_PROFILES.get(role, "通用执行")
            desc = getattr(agent, "description", "") or ""
            detail = f"{profile}；{desc}" if desc else profile
            lines.append(f"- {role.value} ({model_name}): {detail}")
        return "\n".join(lines) if lines else "无"

    @staticmethod
    def _normalize_order(order: Any, names: list[str]) -> list[list[str]]:
        """兼容嵌套与扁平执行顺序，过滤未知/重复项并把未排期模块追加到最后。"""
        if isinstance(order, list) and order and all(isinstance(x, str) for x in order):
            order = [order]
        batches: list[list[str]] = []
        seen: set[str] = set()
        if isinstance(order, list):
            for batch in order:
                if isinstance(batch, str):
                    batch = [batch]
                if not isinstance(batch, list):
                    continue
                cleaned = []
                for name in batch:
                    if isinstance(name, str) and name in names and name not in seen:
                        seen.add(name)
                        cleaned.append(name)
                if cleaned:
                    batches.append(cleaned)
        leftovers = [n for n in names if n not in seen]
        if leftovers:
            batches.append(leftovers)
        return batches

    @staticmethod
    def _split_conflicting_batches(
        batches: list[list[str]],
        modules: list[ModuleSpec],
        working_dir: Optional[str | Path] = None,
    ) -> list[list[str]]:
        """确保共享 target_files 的模块不会被排进同一个并行批次。"""
        by_name = {m.name: m for m in modules}
        result: list[list[str]] = []
        for batch in batches:
            pending = list(batch)
            while pending:
                current: list[str] = []
                deferred: list[str] = []
                for name in pending:
                    mod = by_name.get(name)
                    if not mod:
                        continue
                    conflicts = False
                    # 未声明 target_files 的模块独占串行批次，避免无边界并发写冲突
                    if current:
                        if not mod.target_files:
                            conflicts = True
                        else:
                            for placed_name in current:
                                placed = by_name.get(placed_name)
                                if not placed or not placed.target_files:
                                    conflicts = True
                                    break
                                if _paths_conflict(mod.target_files, placed.target_files, working_dir=working_dir):
                                    conflicts = True
                                    break
                    if conflicts:
                        deferred.append(name)
                    else:
                        current.append(name)
                if current:
                    result.append(current)
                if deferred:
                    console.print(f"[dim]检测到目标文件重叠，已拆分顺延至后续批次: {', '.join(escape(n) for n in deferred)}[/dim]")
                pending = deferred
        return result

    @staticmethod
    def _guard_messages(messages: list[Message]) -> list[Message]:
        """未超过极高阈值时原样透传消息以保护前缀缓存，仅超限后做温和截断保底。"""
        if sum(_estimate_message_chars(m) for m in messages) <= LEADER_CONTEXT_GUARD_CHARS:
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
                new_content = (
                    (new_content or "")[:LEADER_TOOL_KEEP_CHARS]
                    + "\n...[已为控制上下文长度而截断]"
                )
            strip_rc = msg.reasoning_content is not None and i < last_user_idx
            if new_content != msg.content or strip_rc:
                result[i] = replace(
                    msg,
                    content=new_content,
                    reasoning_content=None if strip_rc else msg.reasoning_content,
                )
        return result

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
                    "并发写保护：当前模块与其他模块并行执行，禁止运行非只读命令以免产生写冲突。"
                    "请仅使用只读命令，或通过 share_discovery 记录待整合阶段执行。"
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
                    f"并发写保护：路径 '{raw}' 超出工作区或声明的 target_files 范围 "
                    f"({', '.join(allowed_write_files)})。请勿修改其他模块文件，可通过 share_discovery 上报。"
                )
            if not is_within_target_files(rel, allowed_write_files, working_dir=self.working_dir):
                return (
                    f"并发写保护：路径 '{raw}' 不在当前模块声明的 target_files 范围内 "
                    f"({', '.join(allowed_write_files)})。请勿越界修改共享文件，可通过 share_discovery 记录待整合处理。"
                )
        return None

    async def _run_tool(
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
        denied = (not result.success) and ("denied by user" in (result.error or "").lower())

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
                self.state.record_change(f"[{role}] 命令 `{short_cmd}` (ok)")
                if self.work_history is not None and cmd:
                    self.work_history.add_command(cmd)
        elif result.success:
            meta = result.metadata if isinstance(result.metadata, dict) else {}
            is_created = bool(meta.get("created", True))
            actual_target = str(meta.get("target_path") or path)
            if tool_call.name == "write_file" and path:
                if record is not None:
                    _append_unique(record.files_created if is_created else record.files_modified, path)
                action_label = "创建" if is_created else "覆盖写入"
                self.state.record_change(f"[{role}] {action_label} {path}")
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
                self.state.record_change(f"[{role}] 修改 {path}")
                if self.work_history is not None:
                    self.work_history.add_file_modified(path)
                if self.memory is not None and hasattr(self.memory, "files_modified"):
                    _append_unique(self.memory.files_modified, path)
            elif tool_call.name == "delete_file" and path:
                if record is not None:
                    _append_unique(record.files_deleted, path)
                self.state.record_change(f"[{role}] 删除 {path}")
                if self.work_history is not None:
                    self.work_history.add_file_deleted(path)
            elif tool_call.name in ("move_file", "copy_file") and actual_target:
                if record is not None:
                    _append_unique(record.files_created if is_created else record.files_modified, actual_target)
                self.state.record_change(f"[{role}] {tool_call.name} {actual_target}")
                if self.work_history is not None:
                    if is_created:
                        self.work_history.add_file_created(actual_target)
                    else:
                        self.work_history.add_file_modified(actual_target)
                    if tool_call.name == "move_file":
                        src = str(args.get("source") or "")
                        if src:
                            self.work_history.add_file_deleted(src)
        elif record is not None:
            label = f"{tool_call.name}({path})" if path else tool_call.name
            if denied:
                _append_unique(record.denied_tools, label)
            else:
                _append_unique(record.failed_tools, label)
                record.last_error_detail = self._extract_error_tail(result.error or result.output)

        return result

    async def execute(
        self,
        user_request: str,
        context: str = "",
    ) -> str:
        """执行并行协作完整流程。"""
        
        self.state = CollaborationState(user_request)
        self.tasks = {}
        self.architecture = None
        self.todo_list = TodoList()
        self._design_error = ""
        self.last_result_displayed = False
        self._last_streamed = False
        self.last_error = None

        if not self.agents:
            self.last_error = "没有可用的模型"
            return "没有可用的模型"

        planner = self._pick_agent((ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO, ModelRole.FAST))
        planner_label = planner.role.value if planner else "规划模型"
        ui.print_phase("架构设计", f"{planner_label} 分析需求并设计模块结构")
        self.architecture = await self._design_architecture(user_request, context)
        
        if not self.architecture or not self.architecture.modules:
            msg = f"架构设计失败: {self._design_error}" if self._design_error else "架构设计失败"
            self.last_error = msg
            ui.print_error(msg)
            return msg
        
        modules_info = [
            {"name": m.name, "role": m.role.value, "completed": False, "in_progress": False}
            for m in self.architecture.modules
        ]
        ui.print_module_status(modules_info)
        
        try:
            ui.print_phase("并行实现", "各模型并行实现模块")
            await self._parallel_execution(user_request, context)

            integrator = self._pick_agent((ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO, ModelRole.FAST))
            integrator_label = integrator.role.value if integrator else "整合模型"
            ui.print_phase("整合验证", f"{integrator_label} 整合所有模块")
            result = await self._integrate_modules(user_request, context)
        except asyncio.CancelledError:
            changed = False
            for item in self.todo_list.items:
                if item.status == TodoStatus.IN_PROGRESS:
                    item.status = TodoStatus.FAILED
                    changed = True
            if changed:
                ui.print_todo_list(self.todo_list)
            raise

        ui.print_todo_list(self.todo_list)

        return result
    
    async def _design_architecture(
        self,
        user_request: str,
        context: str,
    ) -> Optional[ArchitecturePlan]:
        """由最强规划模型（优先 Opus）设计整体架构并按四级梯队分配角色。"""
        planner_agent = self._pick_agent(
            (ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO, ModelRole.FAST)
        )
        
        if not planner_agent:
            return self._create_default_architecture(user_request)

        available_roles = self._format_available_roles()
        
        # 根据任务领域选择对应提示词
        if self.domain == "content":
            prompt = f"""分析以下创作需求，设计内容大纲。

用户需求: {user_request}

可用角色（请根据章节复杂度合理分配）:
{available_roles}

上下文:
{context}

请输出JSON格式:
{{
  "tech_stack": "内容格式与风格（如 Markdown, 学术论文, 轻松博客等）",
  "modules": [
    {{
      "name": "章节名称",
      "description": "本章核心内容与目标",
      "interface": "关键要点（Key Points）与字数预估",
      "target_files": ["该章节写入的文件路径"],
      "role": "fast/pro/sonnet/opus"
    }}
  ],
  "interfaces": {{
    "章节名称": "详细的大纲或写作指导"
  }},
  "execution_order": [
    ["可以并行创作的章节列表"],
    ["下一批章节"]
  ]
}}

要求:
1. 确定统一的文风和格式。
2. 将内容拆解为独立的章节或部分。
3. 确保各部分逻辑连贯。
4. 仅从可用角色中为每个部分分配适合的角色。
"""
        else:
            # 默认使用编程任务提示词
            prompt = f"""分析以下需求，设计软件架构。

用户需求: {user_request}

可用角色（请根据模块难度与成本梯队合理分配）:
{available_roles}

上下文:
{context}

请输出JSON格式:
{{
  "tech_stack": "统一的技术栈（如 Python CLI, HTML5/JS, React+Node 等）",
  "modules": [
    {{
      "name": "模块名",
      "description": "模块职责（必须符合统一技术栈）",
      "interface": "接口定义（函数签名、数据结构）",
      "target_files": ["该模块负责创建或修改的文件路径"],
      "role": "fast/pro/sonnet/opus"
    }}
  ],
  "interfaces": {{
    "模块名": "该模块对外暴露的接口详情"
  }},
  "execution_order": [
    ["可以并行执行的模块名列表"],
    ["下一批并行模块"]
  ]
}}

要求:
1. 必须首先确定一个【统一的技术栈】。例如：如果是游戏，决定是纯Python控制台版，还是HTML5网页版，不要混合！
2. 将任务分解为3-6个模块，所有模块必须属于同一个应用，协同工作。
3. 严禁创建两个独立的应用版本（例如：不要同时做一个Python版和一个Web版）。
4. 仅从可用角色中为每个模块分配最适合的角色。
5. 明确模块间的接口依赖。
6. 可以并行的模块放在同一批次，且同批次模块不得共享同一 target_files 写入文件。"""

        messages = [
            Message(
                role=Role.SYSTEM,
                content=f"你是 {planner_agent.role.value.upper()} 模型，负责将复杂任务分解为可并行的子任务。当前任务领域: {self.domain}",
            ),
            Message(role=Role.USER, content=prompt)
        ]
        
        response, call_error = await self._call_agent(planner_agent, messages)
        if call_error:
            self._design_error = call_error
            console.print(f"架构设计失败: {call_error}", style="red", markup=False)
            return None
        
        try:
            # 从响应中提取并校验 JSON
            json_str = _extract_json(response)
            if not json_str:
                raise ValueError("响应中未找到合法 JSON")
                
            plan_dict = json.loads(json_str)
            if not isinstance(plan_dict, dict):
                raise ValueError("架构方案不是 JSON 对象")
            
            modules = []
            used_names: set[str] = set()
            for m in plan_dict.get("modules") or []:
                if not isinstance(m, dict):
                    continue
                # 将角色字符串转为枚举
                role_str = str(m.get("role") or "pro").lower()
                try:
                    role = ModelRole(role_str)
                except ValueError:
                    role = ModelRole.PRO
                role = self._available_role(role)
                
                base_name = str(m.get("name") or "unknown")
                name = base_name
                suffix = 2
                while name in used_names:
                    name = f"{base_name}_{suffix}"
                    suffix += 1
                used_names.add(name)
                
                modules.append(ModuleSpec(
                    name=name,
                    description=str(m.get("description") or ""),
                    interface=str(m.get("interface") or ""),
                    role=role,
                    target_files=_normalize_target_files(m.get("target_files")),
                ))
            
            if not modules:
                raise ValueError("架构方案不包含任何模块")
            
            interfaces = plan_dict.get("interfaces")
            normalized_order = self._normalize_order(
                plan_dict.get("execution_order"), [m.name for m in modules]
            )
            self.architecture = ArchitecturePlan(
                modules=modules,
                interfaces=interfaces if isinstance(interfaces, dict) else {},
                execution_order=self._split_conflicting_batches(normalized_order, modules, working_dir=self.working_dir),
                tech_stack=str(plan_dict.get("tech_stack") or ""),
                domain=self.domain
            )
            
            # 填充任务列表
            self.todo_list.clear()
            for module in modules:
                self.todo_list.add_task(
                    content=f"{module.name}: {module.description}", 
                    id=module.name
                )
            ui.print_todo_list(self.todo_list)
            
            return self.architecture
            
        except Exception as e:
            console.print(f"架构设计失败: {e}", style="red", markup=False)
            # 降级为单模块方案
            fallback = ArchitecturePlan(
                modules=[ModuleSpec(
                    name="core",
                    description="核心实现",
                    interface="main",
                    role=self._available_role(ModelRole.SONNET)
                )],
                interfaces={},
                execution_order=[["core"]],
                tech_stack="默认",
                domain=self.domain
            )
            self.todo_list.clear()
            self.todo_list.add_task(content="core: 核心实现", id="core")
            ui.print_todo_list(self.todo_list)
            return fallback
    
    def _create_default_architecture(self, user_request: str) -> ArchitecturePlan:
        """在解析失败且无规划模型时创建默认架构方案。"""
        console.print(f"[cyan]使用默认架构方案[/cyan]")
        
        modules = [
            ModuleSpec(
                name="core",
                description="核心功能实现",
                interface="主要业务逻辑和数据结构",
                role=self._available_role(ModelRole.PRO),
            ),
            ModuleSpec(
                name="ui",
                description="用户界面实现",
                interface="HTML/CSS/JS界面组件",
                role=self._available_role(ModelRole.SONNET),
            ),
            ModuleSpec(
                name="integration",
                description="整合与测试",
                interface="模块集成和最终验证",
                role=self._available_role(ModelRole.OPUS),
            ),
        ]

        self.todo_list.clear()
        for module in modules:
            self.todo_list.add_task(
                content=f"{module.name}: {module.description}",
                id=module.name,
            )
        ui.print_todo_list(self.todo_list)
        
        return ArchitecturePlan(
            modules=modules,
            interfaces={m.name: m.interface for m in modules},
            execution_order=[["core", "ui"], ["integration"]],
            tech_stack="Python/HTML5混合"
        )
    
    async def _parallel_execution(
        self,
        user_request: str,
        context: str,
    ):
        """按批次并行执行各模块。"""
        if not self.architecture:
            return
        
        for i, module in enumerate(self.architecture.modules):
            task_id = f"module_{i}"
            self.tasks[task_id] = ParallelTask(
                id=task_id,
                description=f"实现 {module.name}: {module.description}",
                role=module.role,
            )
        
        # 初始化并行监控面板
        monitor = ui.create_parallel_monitor("并行执行")
        
        with ui.live_monitor(monitor, refresh_per_second=4):
            for batch_idx, batch in enumerate(self.architecture.execution_order):
                monitor.add_log(f"批次 {batch_idx + 1}: 并行执行 {len(batch)} 个模块")
                
                coroutines = []
                pairs = []
                is_parallel_batch = len(batch) > 1
                for module_name in batch:
                    task = self._find_task_by_module_name(module_name)
                    if task:
                        module = self._find_module_by_name(module_name)
                        if module:
                            monitor.update_task(module.name, "等待中")
                            pairs.append((task, module))
                            coroutines.append(
                                self._execute_module(
                                    task,
                                    module,
                                    user_request,
                                    context,
                                    monitor,
                                    enforce_target_files=is_parallel_batch and bool(module.target_files),
                                )
                            )
                
                if coroutines:
                    results = await asyncio.gather(*coroutines, return_exceptions=True)
                    for (task, module), outcome in zip(pairs, results):
                        if isinstance(outcome, BaseException):
                            task.status = TaskStatus.FAILED
                            task.issues.append(f"执行异常: {outcome}")
                            self._update_todo_item(module.name, task.status)
                            monitor.update_task(module.name, "失败：执行异常")
                            monitor.add_log(f"{module.name}: 执行异常 {outcome}")
                

    def _build_worker_collab_tools(self, task_role: ModelRole) -> list[ToolDefinition]:
        tools = [
            ToolDefinition(
                name="share_discovery",
                description=(
                    "Share a structured interface contract, constraint, or blocker with peer/downstream modules "
                    "and the integrator. Prefer this tool over embedding special text tags."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "description": "Category such as interface, constraint, warning, or blocker.",
                        },
                        "summary": {
                            "type": "string",
                            "description": "Concise factual details (safe to include code/brackets).",
                        },
                    },
                    "required": ["kind", "summary"],
                },
            )
        ]
        other_roles = [r.value for r in self.agents if r != task_role]
        if other_roles:
            tools.append(ToolDefinition(
                name="request_help",
                description=(
                    f"Ask another model role for read-only technical help (max {MAX_HELP_CALLS_PER_MODULE} calls per module). "
                    "The helper automatically receives relevant files and local read-only tools."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "target_role": {
                            "type": "string",
                            "enum": other_roles,
                            "description": "Role of the peer/expert model to consult.",
                        },
                        "question": {
                            "type": "string",
                            "description": "Specific technical question or blocker.",
                        },
                        "relevant_files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional workspace-relative files to preload for the helper.",
                        },
                    },
                    "required": ["target_role", "question"],
                },
            ))
        return tools

    async def _execute_module(
        self,
        task: ParallelTask,
        module: ModuleSpec,
        user_request: str,
        context: str,
        monitor: Any = None,
        *,
        enforce_target_files: bool = False,
    ):
        """带工具与结构化协作协议地执行单个模块。"""
        agent = self.agents.get(task.role)
        if not agent:
            task.status = TaskStatus.FAILED
            self._update_todo_item(module.name, task.status)
            task.issues.append(f"找不到 {task.role.value} 模型")
            if monitor:
                monitor.update_task(module.name, "失败：无可用模型")
                monitor.add_log(f"{module.name}: 找不到 {task.role.value} 模型")
            else:
                console.print(f"  ✗ {module.name}: 找不到 {task.role.value} 模型", style="red", markup=False)
            return
        
        # 使用 task.id + module.name 作为唯一锁归属，避免同角色并发模块互相穿透或误释放锁
        owner_id = f"{task.id}:{module.name}"
        lock_keys = (
            sorted({_norm_rel_path(p, self.working_dir) for p in module.target_files})
            if module.target_files
            else [module.name]
        )
        max_lock_retries = 10
        lock_acquired = False
        for _ in range(max_lock_retries):
            if self.state.acquire_all(lock_keys, owner_id):
                lock_acquired = True
                break
            if monitor:
                monitor.update_task(module.name, f"等待文件锁：{', '.join(lock_keys[:2])}...")
            await asyncio.sleep(1)

        if not lock_acquired:
            task.status = TaskStatus.FAILED
            self._update_todo_item(module.name, task.status)
            task.issues.append(f"无法获取文件锁: {', '.join(lock_keys)}")
            if monitor:
                monitor.update_task(module.name, "失败：获取文件锁超时")
                monitor.add_log(f"{module.name}: 无法获取文件锁")
            else:
                console.print(f"  ✗ 无法获取 {module.name} 的文件锁", style="red", markup=False)
            return

        record = RunRecord()
        task.record = record
        allowed_writes = module.target_files if (enforce_target_files and module.target_files) else None
        owner_label = f"{module.name} ({task.role.value})"
        try:
            task.status = TaskStatus.IN_PROGRESS
            self._update_todo_item(module.name, task.status)
            if monitor:
                monitor.update_task(module.name, f"启动中 ({task.role.value})")
                monitor.add_log(f"{module.name} ({task.role.value}) 开始执行")
            else:
                console.print(f"  > {module.name} ({task.role.value}) 开始执行", style="cyan", markup=False)
            
            interface_info = self._build_interface_info(module)
            shared_ctx_info = self.state.get_relevant_context()

            tech_stack_instruction = ""
            if self.architecture and self.architecture.tech_stack:
                tech_stack_instruction = f"统一技术栈/风格要求: {self.architecture.tech_stack}\n请严格遵守此要求。"
            target_files_text = ", ".join(module.target_files) if module.target_files else "未限定（请仅修改本模块文件）"
            other_roles = [r.value for r in self.agents if r != task.role]
            collab_protocol = (
                "- 发现可供其他模块、修复或整合阶段参考的接口/约束/风险时，调用工具 share_discovery(kind, summary)。"
            )
            if other_roles:
                collab_protocol += (
                    f"\n- 遇到阻碍需要专家协助时，调用工具 request_help(target_role, question, relevant_files)"
                    f"（每模块最多 {MAX_HELP_CALLS_PER_MODULE} 次；可用角色: {', '.join(other_roles)}）。"
                )
    
            # 静态角色、规则、协作协议与共享上下文固定在 SYSTEM，动态模块信息后置到 USER 以复用前缀缓存
            if self.domain == "content":
                system_prompt = build_parallel_worker_system_prompt(
                    role_value=task.role.value,
                    user_request=user_request,
                    shell_rules=get_shell_syntax_rules(),
                    collab_protocol=collab_protocol,
                    context=context,
                    is_content=True,
                    tech_stack_instruction=tech_stack_instruction,
                )
                prompt = f"""撰写以下章节。

章节名: {module.name}
你的任务: {module.description}
要点: {module.interface}
目标文件: {target_files_text}
推荐文件名: {module.name}.md

共享协作状态 (注意避免文件冲突):
{shared_ctx_info}

请使用工具完成创作。"""

                messages = [
                    Message(role=Role.SYSTEM, content=system_prompt),
                    Message(role=Role.USER, content=prompt)
                ]
            else:
                system_prompt = build_parallel_worker_system_prompt(
                    role_value=task.role.value,
                    user_request=user_request,
                    shell_rules=get_shell_syntax_rules(),
                    collab_protocol=collab_protocol,
                    context=context,
                    is_content=False,
                    tech_stack_instruction=tech_stack_instruction,
                )
                prompt = f"""实现以下模块。

模块名: {module.name}
你的任务: {module.description}
接口定义: {module.interface}
目标文件: {target_files_text}
推荐文件名: {module.name}.py 或对应后缀

依赖接口:
{interface_info}

共享协作状态 (注意避免文件冲突):
{shared_ctx_info}

请使用工具完成代码实现。"""

                messages = [
                    Message(role=Role.SYSTEM, content=system_prompt),
                    Message(role=Role.USER, content=prompt)
                ]
            
            tools = [
                t for t in self.tool_registry.get_all_definitions() if t.name != "todo_write"
            ] + self._build_worker_collab_tools(task.role)
            max_iterations = self._stage_max_iterations(self.DEFAULT_MODULE_STEPS)
            tool_calls_count = 0
            had_successful_tool = False
            help_calls_used = 0
            seen_discovery_idx = self.state.discovery_count()
            loop_detector = LoopDetector()
            pending_nudge: Optional[str] = None
            
            for i in range(max_iterations):
                # 增量同步运行期间其他模块新发布的发现
                if i > 0:
                    new_disc = self.state.get_discoveries(since=seen_discovery_idx)
                    if new_disc:
                        seen_discovery_idx += len(new_disc)
                        peer_disc = [d for d in new_disc if d.discoverer != owner_label]
                        if peer_disc:
                            sync_block = "\n".join(
                                ["\n\n[新共享发现]"]
                                + [f"- [{d.discoverer} | {d.discovery_type}] {d.content[:400]}" for d in peer_disc]
                            )
                            if messages and messages[-1].role == Role.TOOL:
                                messages[-1] = replace(messages[-1], content=(messages[-1].content or "") + sync_block)
                            else:
                                pending_nudge = (pending_nudge + "\n" + sync_block) if pending_nudge else sync_block.strip()

                record.steps_used += 1
                step_msg = f"步骤 {i+1}/{max_iterations}"
                if monitor:
                    monitor.update_task(module.name, step_msg)

                req_messages = self._guard_messages(messages)
                if pending_nudge:
                    req_messages = list(req_messages) + [Message(role=Role.USER, content=pending_nudge)]
                    pending_nudge = None
                
                response, call_error = await self._call_agent_with_tools(
                    agent, 
                    req_messages,
                    tools, 
                    use_live_stream=False,
                    monitor=monitor,
                    task_name=module.name
                )
                messages.append(response)
                
                content = response.content or ""
                if call_error and not response.tool_calls:
                    record.error = call_error
                    task.status = TaskStatus.FAILED
                    task.issues.append(call_error)
                    self._update_todo_item(module.name, task.status)
                    if monitor:
                        monitor.update_task(module.name, "失败：API 错误")
                        monitor.add_log(f"{module.name}: API 错误")
                    else:
                        console.print(f"  ✗ {module.name}: API 错误", style="red", markup=False)
                    return

                if not response.tool_calls and not content.strip() and not had_successful_tool:
                    record.error = "模型返回空响应且无成功工具执行"
                    task.status = TaskStatus.FAILED
                    task.issues.append(record.error)
                    self._update_todo_item(module.name, task.status)
                    if monitor:
                        monitor.update_task(module.name, "失败：空响应")
                        monitor.add_log(f"{module.name}: 模型返回空响应")
                    else:
                        console.print(f"  ✗ {module.name}: 空响应", style="red", markup=False)
                    return

                if not response.tool_calls:
                    task.code_output = content
                    task.status = TaskStatus.COMPLETED
                    task.result = f"{module.name} 实现完成"
                    self._update_todo_item(module.name, task.status)
                    if monitor:
                        monitor.update_task(module.name, "已完成")
                        monitor.add_log(f"{module.name}: 已完成（{tool_calls_count} 次工具调用）")
                    else:
                        console.print(f"  ✓ {module.name}: 已完成（{tool_calls_count} 次工具调用）", style="green", markup=False)
                    return

                any_succeeded = False
                any_mutated = False
                for tool_call in response.tool_calls:
                    tool_calls_count += 1
                    args = tool_call.arguments if isinstance(tool_call.arguments, dict) else {}
                    if tool_call.name in _COLLAB_TOOL_NAMES and tool_call.parse_error:
                        messages.append(Message(
                            Role.TOOL,
                            f"Error: {tool_call.parse_error}。协作工具未执行，请重试。",
                            tool_call_id=tool_call.id,
                        ))
                        continue
                    if tool_call.name == "share_discovery":
                        kind = str(args.get("kind") or "info").strip()
                        summary = str(args.get("summary") or "").strip()
                        if not summary:
                            messages.append(Message(Role.TOOL, "Error: summary is required.", tool_call_id=tool_call.id))
                        else:
                            self.state.add_discovery(owner_label, kind, summary)
                            any_succeeded = True
                            if monitor:
                                monitor.add_log(f"{module.name}: 已共享 {kind} 发现")
                            messages.append(Message(
                                Role.TOOL,
                                f"已共享发现（{kind}），后续模块与整合阶段将收到此信息。",
                                tool_call_id=tool_call.id,
                            ))
                    elif tool_call.name == "request_help":
                        if help_calls_used >= MAX_HELP_CALLS_PER_MODULE:
                            messages.append(Message(
                                Role.TOOL,
                                f"Error: 已达到单模块求助上限 ({MAX_HELP_CALLS_PER_MODULE})，请自行推进或通过 share_discovery 记录阻塞。",
                                tool_call_id=tool_call.id,
                            ))
                        else:
                            if monitor:
                                monitor.update_task(module.name, "请求协助中")
                            ok_help, help_text = await self._handle_help_tool(
                                task, module, args, context, record, monitor=monitor
                            )
                            if ok_help:
                                help_calls_used += 1
                                any_succeeded = True
                            messages.append(Message(Role.TOOL, help_text, tool_call_id=tool_call.id))
                    else:
                        if monitor:
                            monitor.update_task(module.name, f"执行 {tool_call.name}")
                        result = await self._run_tool(
                            tool_call,
                            agent.role.value,
                            record=record,
                            allowed_write_files=allowed_writes,
                        )
                        if result.success:
                            any_succeeded = True
                            had_successful_tool = True
                            if tool_call.name in _WRITE_GUARD_TOOLS:
                                any_mutated = True
                        messages.append(result.to_message(tool_call.id))

                action, reason = loop_detector.record_turn(
                    response.tool_calls,
                    any_succeeded=any_succeeded,
                    any_mutated=any_mutated,
                )
                if action == "warn":
                    pending_nudge = build_loop_warning_message(reason, allow_ask_user=False)
                elif action == "halt":
                    record.error = f"检测到循环或停滞：{reason}"
                    task.status = TaskStatus.FAILED
                    task.issues.append(record.error)
                    self._update_todo_item(module.name, task.status)
                    if monitor:
                        monitor.update_task(module.name, "失败：循环停滞")
                        monitor.add_log(f"{module.name}: 循环停滞已停止")
                    return

            record.hit_max_steps = True
            task.status = TaskStatus.FAILED
            self._update_todo_item(module.name, task.status)
            task.issues.append(f"达到最大迭代次数 ({max_iterations})")
            if monitor:
                monitor.update_task(module.name, f"失败：达到最大步数 ({max_iterations})")
                monitor.add_log(f"{module.name}: 达到最大步数 ({max_iterations})")
            else:
                console.print(f"  ✗ {module.name}: 达到最大步数 ({max_iterations})", style="red", markup=False)
        finally:
            self.state.release_all(lock_keys, owner_id)
    
    async def _repair_module(
        self,
        task: ParallelTask,
        module: ModuleSpec,
        user_request: str,
        context: str,
    ):
        """使用反思机制修复失败模块（优先 Opus）。"""
        opus = self._pick_agent(
            (ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO, ModelRole.FAST)
        )
        if not opus:
            return
        
        ui.print_phase("模块修复", f"反思修复 {module.name}")
        
        # 第一步：分析失败原因
        prev_ledger = _format_run_ledger(task.record) if task.record else "（无执行账单）"
        discoveries_text = self.state.format_discoveries() or "（无）"
        changes_list = self.state.get_changes()
        changes_text = "\n".join(f"- {c}" for c in changes_list[-20:]) if changes_list else "（无）"
        repair_system = f"""你是专家，负责诊断并修复失败的模块。首先分析问题。
用户需求: {user_request}

{get_shell_syntax_rules()}

共享工作区上下文:
{context}"""
        analysis_prompt = f"""分析 {module.name} 模块失败的原因。

模块描述: {module.description}
接口定义: {module.interface}

之前的客观执行账单:
{prev_ledger}

之前的错误日志:
{chr(10).join(task.issues) if task.issues else '达到最大迭代次数'}

本轮已完成变更:
{changes_text}

各模块已共享发现:
{discoveries_text}

请简要分析失败原因，并提出具体的修复计划。不要写代码，只分析。"""

        messages = [
            Message(role=Role.SYSTEM, content=repair_system),
            Message(role=Role.USER, content=analysis_prompt)
        ]
        
        analysis, call_error = await self._call_agent(opus, messages, use_live_stream=False)
        if call_error:
            console.print(f"  ✗ {module.name}: 修复分析失败（{call_error}）", style="red", markup=False)
            return
        console.print(f"- {module.name}: 诊断完成，开始执行修复", style="dim", markup=False)
        
        messages.append(Message(role=Role.ASSISTANT, content=analysis))
        
        # 第二步：执行修复
        fix_prompt = f"""基于以上分析，请直接修复该模块。
        
        要求:
        1. 使用工具创建或修改必要的文件。
        2. 确保符合接口定义与已共享发现。
        3. 解决分析中指出的问题。
        
        请直接行动。"""
        
        messages.append(Message(role=Role.USER, content=fix_prompt))
        
        tools = [
            t for t in self.tool_registry.get_all_definitions() if t.name != "todo_write"
        ]
        
        repair_record = RunRecord()
        loop_detector = LoopDetector()
        pending_nudge: Optional[str] = None
        had_successful_tool = False
        max_iterations = self._stage_max_iterations(self.DEFAULT_REPAIR_STEPS)
        for i in range(max_iterations):
            repair_record.steps_used += 1
            console.print(f"- {module.name}: 修复步骤 {i+1}/{max_iterations}", style="dim", markup=False)
            req_messages = self._guard_messages(messages)
            if pending_nudge:
                req_messages = list(req_messages) + [Message(role=Role.USER, content=pending_nudge)]
                pending_nudge = None
            response, call_error = await self._call_agent_with_tools(
                opus, req_messages, tools, use_live_stream=False
            )
            messages.append(response)
            
            if call_error and not response.tool_calls:
                repair_record.error = call_error
                console.print(f"  ✗ {module.name}: {call_error}", style="red", markup=False)
                break
            
            if not response.tool_calls:
                if not (response.content or "").strip() and not had_successful_tool:
                    repair_record.error = "修复阶段模型返回空响应且无成功工具执行"
                    console.print(f"  ✗ {module.name}: {repair_record.error}", style="red", markup=False)
                    break
                task.code_output = response.content
                task.record = repair_record
                task.status = TaskStatus.COMPLETED
                task.result = f"{module.name} 修复成功"
                self._update_todo_item(module.name, task.status)
                console.print(f"  ✓ {module.name}: 修复成功", style="green", markup=False)
                return
            
            any_succeeded = False
            any_mutated = False
            for tool_call in response.tool_calls:
                result = await self._run_tool(tool_call, opus.role.value, record=repair_record)
                if result.success:
                    any_succeeded = True
                    had_successful_tool = True
                    if tool_call.name in _WRITE_GUARD_TOOLS:
                        any_mutated = True
                messages.append(result.to_message(tool_call.id))

            action, reason = loop_detector.record_turn(
                response.tool_calls,
                any_succeeded=any_succeeded,
                any_mutated=any_mutated,
            )
            if action == "warn":
                pending_nudge = build_loop_warning_message(reason, allow_ask_user=False)
            elif action == "halt":
                repair_record.error = f"修复陷入循环或停滞：{reason}"
                break

        repair_record.hit_max_steps = repair_record.steps_used >= max_iterations and not repair_record.error
        task.record = repair_record
        console.print(f"  ✗ {module.name}: 修复失败", style="red", markup=False)
    
    def _preload_helper_files(self, raw_files: Any) -> str:
        if not isinstance(raw_files, list) or not raw_files:
            return ""
        root = Path(self.working_dir).resolve()
        blocks: list[str] = []
        max_bytes = 65536
        for raw in raw_files[:4]:
            rel_str = str(raw or "").strip()
            if not rel_str:
                continue
            try:
                target = (root / rel_str.replace("\\", "/")).resolve()
            except OSError:
                continue
            if not target.is_relative_to(root) or not target.is_file() or is_binary_file(target):
                continue
            rel = target.relative_to(root).as_posix()
            # 敏感文件须经 ToolRegistry 审批门禁，禁止在 request_help 预读阶段绕过确认直发模型
            if (
                (_is_sensitive_file_path(rel_str) or _is_sensitive_file_path(target.name))
                and self.tool_registry._needs_approval("read_file", "standard", {"file_path": rel}, self.working_dir)
            ):
                continue
            try:
                size = target.stat().st_size
                with open(target, "rb") as f:
                    if size <= max_bytes:
                        raw_bytes = f.read(max_bytes)
                    else:
                        head = f.read(max_bytes // 2)
                        f.seek(-max_bytes // 2, 2)
                        tail = f.read(max_bytes // 2)
                        raw_bytes = head + b"\n... [truncated] ...\n" + tail
                text = decode_preview(raw_bytes)
            except OSError:
                continue
            blocks.append(f'<file path="{rel}">\n{clip_head_tail(text, 3000)}\n</file>')
        return "\n\n".join(blocks)

    async def _handle_help_tool(
        self,
        task: ParallelTask,
        module: ModuleSpec,
        args: dict[str, Any],
        context: str,
        record: RunRecord,
        monitor: Any = None,
    ) -> tuple[bool, str]:
        """处理结构化 request_help 工具调用：预读相关文件并向 Helper 开放只读工具。"""
        question = str(args.get("question") or "").strip()
        if not question:
            return False, "Error: question is required."

        target_raw = str(args.get("target_role") or "").strip().lower()
        role_map = {r.value: r for r in ModelRole}
        helper_role = role_map.get(target_raw)
        if helper_role is None:
            return False, f"Error: 无效的 target_role '{target_raw}'。"
        if helper_role == task.role:
            return False, "Error: 不能向自己的角色发起 request_help，请选择其他可用角色。"
        helper = self.agents.get(helper_role)
        if not helper:
            return False, f"Error: 请求的 {target_raw} 模型不可用。"

        if monitor:
            monitor.add_log(f"{module.name} 请求 {helper_role.value} 只读协助")
        else:
            console.print(f"- {module.name} 请求 {helper_role.value} 只读协助", style="dim", markup=False)

        preloaded = await asyncio.to_thread(self._preload_helper_files, args.get("relevant_files"))
        discoveries_text = self.state.format_discoveries() or "（无）"
        ledger_text = _format_run_ledger(record)
        extra_files = f"\n\n相关文件预览:\n{preloaded}" if preloaded else ""

        helper_system = (
            f"你是 {helper_role.value} 专家，提供有事实依据的只读技术协助。\n"
            "你可以使用本地只读工具（read_file/search_code/list_directory 等）进一步核查，禁止修改文件。\n\n"
            f"工作区上下文:\n{context}"
        )
        prompt = (
            f"你的同事（{module.name} / {task.role.value}）在实现模块时遇到阻碍，请基于事实协助解决。\n\n"
            f"求助问题: {question}\n\n"
            f"求助者当前客观账单:\n{ledger_text}\n\n"
            f"已共享发现:\n{discoveries_text}"
            f"{extra_files}\n\n"
            "请给出具体、可执行的解决方案或代码建议。"
        )
        messages = [
            Message(role=Role.SYSTEM, content=helper_system),
            Message(role=Role.USER, content=prompt),
        ]
        readonly_defs = [
            d for d in self.tool_registry.get_all_definitions()
            if d.name in READ_ONLY_TOOLS and d.name != "todo_write"
        ]

        last_reply = ""
        helper_steps = (
            min(MAX_HELPER_STEPS, self.max_turns)
            if (self._raw_max_turns > 0 and self.max_turns is not None)
            else MAX_HELPER_STEPS
        )
        for _ in range(helper_steps):
            response, call_error = await self._call_agent_with_tools(
                helper, messages, readonly_defs, use_live_stream=False
            )
            messages.append(response)
            if call_error and not response.tool_calls:
                return False, f"Error: 协助调用失败：{call_error}"
            if response.content and response.content.strip():
                last_reply = response.content.strip()
            if not response.tool_calls:
                return True, f"[{helper_role.value} 协助回复]\n{last_reply or '（无正文建议）'}"
            for tc in response.tool_calls:
                if tc.name not in READ_ONLY_TOOLS:
                    messages.append(Message(
                        Role.TOOL,
                        f"Error: 协助模式仅允许本地只读工具，禁止执行 '{tc.name}'。",
                        tool_call_id=tc.id,
                    ))
                    continue
                result = await self.tool_registry.execute(tc, self.working_dir, role=helper_role.value)
                messages.append(result.to_message(tc.id))

        return True, f"[{helper_role.value} 协助回复]\n{last_reply or '（已完成只读排查但未产出最终总结）'}"
    
    async def _integrate_modules(
        self,
        user_request: str,
        context: str,
    ) -> str:
        """整合全部模块并直接输出最终完成报告（优先 Opus）。"""
        opus = self._pick_agent(
            (ModelRole.OPUS, ModelRole.SONNET, ModelRole.PRO, ModelRole.FAST)
        )
        
        if not opus:
            self.last_error = "没有可用的整合模型"
            return "没有可用的整合模型"
        
        failed_modules = []
        for task in self.tasks.values():
            if task.status != TaskStatus.COMPLETED:
                module = self._find_module_by_task(task)
                if module:
                    failed_modules.append(module)
        
        if failed_modules:
            console.print(f"- 发现 {len(failed_modules)} 个失败模块，尝试修复", style="yellow", markup=False)

            for module in failed_modules:
                task = self._find_task_by_module_name(module.name)
                if task:
                    await self._repair_module(task, module, user_request, context)
        
        module_outputs = []
        for task in self.tasks.values():
            module = self._find_module_by_task(task)
            if module:
                status_icon = "✓" if task.status == TaskStatus.COMPLETED else "✗"
                ledger_text = _format_run_ledger(task.record) if task.record else "（无执行账单）"
                module_outputs.append(f"""
=== {module.name} {status_icon} ===
描述: {module.description}
接口: {module.interface}
实现状态: {task.status.value}
{ledger_text}
Worker 汇报:
{clip_head_tail(task.code_output, 1200) if task.code_output else "(无输出)"}
""")
        
        discoveries_text = self.state.format_discoveries() or "（无）"
        changes_list = self.state.get_changes()
        changes_text = "\n".join(f"- {c}" for c in changes_list[-30:]) if changes_list else "（无）"

        tech_stack_instruction = ""
        if self.architecture and self.architecture.tech_stack:
            tech_stack_instruction = f"\n统一风格/技术栈: {self.architecture.tech_stack}"

        if self.domain == "content":
            chapter_files = (
                ", ".join(f"{m.name}.md" for m in self.architecture.modules)
                if self.architecture and self.architecture.modules
                else "*.md"
            )
            prompt = f"""整合所有章节，生成完整的内容文档。
        
用户需求: {user_request}
{tech_stack_instruction}

本轮已完成变更:
{changes_text}

各模块已共享发现:
{discoveries_text}

各章节摘要:
{''.join(module_outputs)}

要求:
1. 读取所有章节文件 ({chapter_files})
2. 将它们合并为一个完整的文档 (如 final_content.md)
3. 添加必要的过渡、目录和引言
4. 确保格式统一
5. 删除临时的章节文件
6. 全部完成后直接输出简洁的最终完成报告（功能概述、实际生成的文件列表、使用说明）。"""
        else:
            prompt = f"""整合所有模块，生成完整的可运行代码。
        
用户需求: {user_request}
{tech_stack_instruction}

本轮已完成变更:
{changes_text}

各模块已共享发现:
{discoveries_text}

各模块实现摘要:
{''.join(module_outputs)}

接口定义:
{json.dumps(self.architecture.interfaces if self.architecture else {}, indent=2, ensure_ascii=False)}

要求:
1. 根据客观执行账单检查各模块是否已创建文件（使用 list_directory 和 read_file）
2. 如果文件已存在，验证其内容并进行必要的修改以确保接口兼容
3. 如果文件不存在，根据接口定义和汇报创建文件
4. 修复任何冲突并执行必要验证
5. 确保最终产物符合统一技术栈要求，删除不相关的临时文件
6. 全部完成后直接输出简洁的最终完成报告（完成的功能概述、实际创建/修改的文件列表、使用与验证说明）。

重要：必须确保所有必要的文件都存在且内容正确！"""

        messages = [
            Message(
                role=Role.SYSTEM,
                content=(
                    f"你是 {opus.role.value.upper()} 模型，负责整合所有工作成果。当前领域: {self.domain}\n\n"
                    f"{get_shell_syntax_rules()}"
                ),
            ),
            Message(role=Role.USER, content=prompt)
        ]
        
        tools = [
            t for t in self.tool_registry.get_all_definitions() if t.name != "todo_write"
        ]
        
        last_reply = ""
        integration_failed = ""
        last_streamed = False
        had_successful_tool = False
        integration_record = RunRecord()
        
        try:
            max_iterations = self._stage_max_iterations(self.MAX_INTEGRATION_STEPS)
            loop_detector = LoopDetector()
            pending_nudge: Optional[str] = None
            for i in range(max_iterations):
                integration_record.steps_used += 1
                console.print(f"- 整合步骤 {i+1}/{max_iterations}", style="dim", markup=False)
                req_messages = self._guard_messages(messages)
                if pending_nudge:
                    req_messages = list(req_messages) + [Message(role=Role.USER, content=pending_nudge)]
                    pending_nudge = None
                response, call_error = await self._call_agent_with_tools(opus, req_messages, tools)
                messages.append(response)
                last_streamed = self._last_streamed
                
                if call_error:
                    console.print(f"  整合: {call_error}", style="red", markup=False)
                    if not response.tool_calls:
                        integration_failed = call_error
                        break
                elif response.content and response.content.strip():
                    last_reply = response.content
                
                if not response.tool_calls:
                    break
                
                any_succeeded = False
                any_mutated = False
                for tool_call in response.tool_calls:
                    result = await self._run_tool(tool_call, opus.role.value, record=integration_record)
                    if result.success:
                        any_succeeded = True
                        had_successful_tool = True
                        if tool_call.name in _WRITE_GUARD_TOOLS:
                            any_mutated = True
                    messages.append(result.to_message(tool_call.id))

                action, reason = loop_detector.record_turn(
                    response.tool_calls,
                    any_succeeded=any_succeeded,
                    any_mutated=any_mutated,
                )
                if action == "warn":
                    pending_nudge = build_loop_warning_message(reason, allow_ask_user=False)
                elif action == "halt":
                    integration_failed = f"整合阶段检测到循环或停滞（{reason}），已停止。"
                    break
            else:
                integration_failed = f"整合阶段已达到最大步数 ({max_iterations})，任务可能未完成。"
        except Exception as e:
            console.print(f"整合过程出错: {e}", style="red", markup=False)
            integration_failed = str(e)
        
        root = Path(self.working_dir).resolve()
        touched_rel: set[str] = set()
        for raw_p in (*integration_record.files_created, *integration_record.files_modified):
            if not raw_p:
                continue
            cand = Path(raw_p)
            if not cand.is_absolute():
                cand = root / raw_p
            try:
                # 执行账单包含后来被删除或移走的临时产物，只采信最终落盘的文件。
                target = cand.resolve(strict=True)
                rel = target.relative_to(root).as_posix()
                if target.is_file() or (target.is_dir() and any(p.is_file() for p in target.rglob("*"))):
                    touched_rel.add(_norm_rel_path(rel, self.working_dir))
            except (OSError, ValueError):
                continue

        # 仅当整合阶段实际写入并落盘了该失败模块声明的全部 target_files（目录型目标匹配其下写入）时，才视为完成补救
        unfinished: list[str] = []
        for task in self.tasks.values():
            if task.status == TaskStatus.COMPLETED:
                continue
            mod = self._find_module_by_task(task)
            if mod is not None and mod.target_files:
                all_salvaged = True
                for tf in mod.target_files:
                    tf_norm = _norm_rel_path(tf, self.working_dir)
                    tf_cand = Path(tf)
                    tf_path = tf_cand if tf_cand.is_absolute() else (root / tf)
                    if tf_path.is_dir():
                        matched = (
                            tf_norm in touched_rel
                            or (tf_norm == "." and bool(touched_rel))
                            or any(p.startswith(tf_norm + "/") for p in touched_rel)
                        )
                    else:
                        matched = tf_norm in touched_rel and tf_path.exists()
                    if not matched:
                        all_salvaged = False
                        break
                if all_salvaged:
                    task.status = TaskStatus.COMPLETED
                    self._update_todo_item(mod.name, TaskStatus.COMPLETED, emit=False)
                    continue
            unfinished.append(mod.name if mod else task.id)

        final_content = last_reply
        if not integration_failed and not final_content.strip() and not had_successful_tool:
            integration_failed = "整合阶段模型返回了空响应。"
        elif not integration_failed and unfinished:
            integration_failed = (
                f"以下模块实现及修复均失败，且整合阶段未补齐目标文件：{', '.join(unfinished)}"
            )
        if integration_failed:
            self.last_error = integration_failed
            if not final_content.strip():
                self.last_result_displayed = False
                return integration_failed
            warning = f"[整合告警] {integration_failed}"
            if last_streamed:
                console.print(f"\n{warning}", style="yellow", markup=False)
                self.last_result_displayed = True
            else:
                self.last_result_displayed = False
            return f"{final_content}\n\n{warning}"
        self.last_result_displayed = bool(last_streamed and final_content)
        return final_content or "整合已完成。"
    
    def _build_interface_info(self, module: ModuleSpec) -> str:
        """根据依赖关系构建其他模块的接口参考信息。"""
        if not self.architecture or not self.architecture.interfaces:
            return "无依赖接口定义"
            
        info = []
        for name, interface in self.architecture.interfaces.items():
            if name != module.name:
                info.append(f"\n[{name}] 接口定义:\n{interface}")
                
                # 若已有实现结果，附带客观账单和汇报片段
                task = self._find_task_by_module_name(name)
                if task and task.record:
                    info.append(_format_run_ledger(task.record))
                if task and task.code_output:
                    info.append(f"实现参考:\n{clip_head_tail(task.code_output, 1000)}")
        
        return "\n".join(info) if info else "无其他模块接口"
    
    def _find_task_by_module_name(self, name: str) -> Optional[ParallelTask]:
        for i, module in enumerate(self.architecture.modules if self.architecture else []):
            if module.name == name:
                return self.tasks.get(f"module_{i}")
        return None
    
    def _find_module_by_name(self, name: str) -> Optional[ModuleSpec]:
        for module in self.architecture.modules if self.architecture else []:
            if module.name == name:
                return module
        return None
    
    def _find_module_by_task(self, task: ParallelTask) -> Optional[ModuleSpec]:
        idx = int(task.id.replace("module_", ""))
        if self.architecture and idx < len(self.architecture.modules):
            return self.architecture.modules[idx]
        return None
    
    async def _call_agent(
        self, 
        agent: Any, 
        messages: list[Message], 
        timeout: int = 600, 
        use_live_stream: bool = True,
        task_name: str = ""
    ) -> tuple[str, Optional[str]]:
        """无工具调用模型代理，返回 (文本内容, 错误信息)。"""
        role_name = agent.role.value if hasattr(agent, 'role') else 'unknown'
        try:
            messages, max_tokens = fit_model_request(
                messages, [], int(getattr(agent, "context_window", 0) or DEFAULT_CONTEXT_WINDOW),
                agent.max_tokens or self.max_tokens,
            )
            stats.record_call(role=role_name)
            if use_live_stream:
                with ui.create_live_session() as session:
                    response = await agent.client.chat_stream(
                        messages=messages,
                        tools=[],
                        max_tokens=max_tokens,
                        temperature=self.temperature,
                        on_content=lambda c: session.update_content(c),
                        on_thinking=lambda t: session.update_thinking(t),
                    )
                stats.record_usage(role_name, getattr(response, "usage", None))
                return response.content or "", None
            else:
                response = await asyncio.wait_for(
                    agent.client.chat_stream(
                        messages=messages,
                        tools=[],
                        max_tokens=max_tokens,
                        temperature=self.temperature,
                    ),
                    timeout=timeout
                )
                stats.record_usage(role_name, getattr(response, "usage", None))
                if task_name:
                    console.print(f"- {task_name}: 已完成", style="dim", markup=False)
                return response.content or "", None
        except asyncio.TimeoutError:
            return "", f"API调用超时 ({timeout}秒)"
        except Exception as e:
            return "", str(e)
    
    async def _call_agent_with_tools(
        self,
        agent: Any,
        messages: list[Message],
        tools: list,
        timeout: int = 600,
        use_live_stream: bool = True,
        monitor: Any = None,
        task_name: str = "",
    ) -> tuple[Message, Optional[str]]:
        """带工具定义调用模型代理，返回 (消息响应, 错误信息) 以避免并发覆盖。"""
        role_name = agent.role.value if hasattr(agent, 'role') else 'unknown'
        self._last_streamed = False
        
        try:
            messages, max_tokens = fit_model_request(
                messages, tools, int(getattr(agent, "context_window", 0) or DEFAULT_CONTEXT_WINDOW),
                agent.max_tokens or self.max_tokens,
            )
            stats.record_call(role=role_name)
            if use_live_stream:
                with ui.create_live_session() as session:
                    def on_content(c):
                        if c:
                            self._last_streamed = True
                        session.update_content(c)

                    def on_tool_update(name, args):
                        session.update_tool(name, args)
                        
                    response = await agent.client.chat_stream(
                        messages=messages,
                        tools=tools,
                        max_tokens=max_tokens,
                        temperature=self.temperature,
                        on_content=on_content,
                        on_thinking=lambda t: session.update_thinking(t),
                        on_tool_update=on_tool_update,
                    )
                stats.record_usage(role_name, getattr(response, "usage", None))
                return response, None
            else:
                # Worker 静默流式执行：仅更新状态标签，不输出具体内容或字数
                last_state = [""]

                def set_state(state: str):
                    if state == last_state[0]:
                        return
                    last_state[0] = state
                    if monitor and task_name:
                        monitor.update_task(task_name, state)

                def on_tool_update(name, _args):
                    if name:
                        set_state(f"准备 {name}")

                set_state("思考中")
                response = await asyncio.wait_for(
                    agent.client.chat_stream(
                        messages=messages,
                        tools=tools,
                        max_tokens=max_tokens,
                        temperature=self.temperature,
                        on_content=lambda _c: set_state("生成中"),
                        on_thinking=lambda _t: set_state("思考中"),
                        on_tool_update=on_tool_update,
                    ),
                    timeout=timeout
                )

                stats.record_usage(role_name, getattr(response, "usage", None))
                return response, None
        except asyncio.TimeoutError:
            err = f"API调用超时 ({timeout}秒)"
            return Message(role=Role.ASSISTANT, content=f"Error: {err}"), err
        except Exception as e:
            err = str(e)
            return Message(role=Role.ASSISTANT, content=f"Error: {err}"), err
