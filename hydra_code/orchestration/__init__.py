"""基于角色的模型路由与多模型协作编排。"""

from .roles import ModelRole, ROLE_PROFILES
from .coordinator import DynamicCoordinator, TaskComplexity
from .leader import LeaderCollaborator
from .loop_guard import LoopDetector, is_interactive_terminal, resolve_max_turns
from .parallel import ParallelCollaborator, ParallelTask, ModuleSpec, ArchitecturePlan

__all__ = [
    "ModelRole",
    "ROLE_PROFILES",
    "DynamicCoordinator",
    "TaskComplexity",
    "LeaderCollaborator",
    "LoopDetector",
    "is_interactive_terminal",
    "resolve_max_turns",
    "ParallelCollaborator",
    "ParallelTask",
    "ModuleSpec",
    "ArchitecturePlan",
]
