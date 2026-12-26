"""
Hydra Code 工具系统。
提供文件操作、命令执行、代码搜索、网页读取、风险分级评估与文件快照回滚能力。
"""

from .base import (
    READ_ONLY_TOOLS,
    Tool,
    ToolRegistry,
    ToolResult,
    assess_tool_risk,
    extract_command_prefix,
    get_session_allow_scope,
    is_readonly_command,
)
from .checkpoints import CheckpointManager
from .file_tools import (
    ReadFileTool, WriteFileTool, EditFileTool, ListDirectoryTool, SearchFilesTool,
    DeleteFileTool, CreateDirectoryTool, MoveFileTool, CopyFileTool, GetFileInfoTool,
)
from .command_tools import BackgroundJobManager, CheckCommandTool, RunCommandTool, StopCommandTool
from .codebase_tools import SearchCodebaseTool
from .network_tools import FetchUrlTool
from .todo_tools import TodoWriteTool

__all__ = [
    "READ_ONLY_TOOLS",
    "assess_tool_risk",
    "extract_command_prefix",
    "get_session_allow_scope",
    "is_readonly_command",
    "CheckpointManager",
    "Tool",
    "ToolRegistry",
    "ToolResult",
    "ReadFileTool",
    "WriteFileTool",
    "EditFileTool",
    "ListDirectoryTool",
    "SearchFilesTool",
    "DeleteFileTool",
    "CreateDirectoryTool",
    "MoveFileTool",
    "CopyFileTool",
    "GetFileInfoTool",
    "BackgroundJobManager",
    "RunCommandTool",
    "CheckCommandTool",
    "StopCommandTool",
    "SearchCodebaseTool",
    "FetchUrlTool",
    "TodoWriteTool",
    "get_default_tools",
]


def get_default_tools() -> list[Tool]:
    job_manager = BackgroundJobManager()
    return [
        ReadFileTool(),
        WriteFileTool(),
        EditFileTool(),
        ListDirectoryTool(),
        SearchFilesTool(),
        DeleteFileTool(),
        CreateDirectoryTool(),
        MoveFileTool(),
        CopyFileTool(),
        GetFileInfoTool(),
        RunCommandTool(job_manager),
        CheckCommandTool(job_manager),
        StopCommandTool(job_manager),
        SearchCodebaseTool(),
        FetchUrlTool(),
        TodoWriteTool(),
    ]
