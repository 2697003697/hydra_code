"""Role-based model routing and collaboration."""

from .roles import ModelRole
from .coordinator import DynamicCoordinator, TaskComplexity
from .leader import LeaderCollaborator
from .parallel import ParallelCollaborator, ParallelTask, ModuleSpec, ArchitecturePlan

__all__ = [
    "ModelRole",
    "DynamicCoordinator",
    "TaskComplexity",
    "LeaderCollaborator",
    "ParallelCollaborator",
    "ParallelTask",
    "ModuleSpec",
    "ArchitecturePlan",
]
