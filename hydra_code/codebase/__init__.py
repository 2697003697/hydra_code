"""
代码库理解与索引模块。
提供按需加载的智能上下文构建、忽略规则、二进制检测与项目规范加载能力。
"""

from .context import (
    SmartContext,
    WorkHistory,
    FileInfo,
    get_smart_context,
    LANGUAGE_EXTENSIONS,
    IGNORE_DIRS,
    PRIORITY_EXTENSIONS,
)
from .ignore import DEFAULT_IGNORE_DIRS, GitIgnoreMatcher, is_binary_file
from .instructions import load_project_instructions
from .mentions import expand_at_mentions
from .repo_map import build_repo_map, extract_file_symbols

__all__ = [
    "SmartContext",
    "WorkHistory",
    "FileInfo",
    "get_smart_context",
    "LANGUAGE_EXTENSIONS",
    "IGNORE_DIRS",
    "PRIORITY_EXTENSIONS",
    "DEFAULT_IGNORE_DIRS",
    "GitIgnoreMatcher",
    "is_binary_file",
    "load_project_instructions",
    "expand_at_mentions",
    "build_repo_map",
    "extract_file_symbols",
]
