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
]
