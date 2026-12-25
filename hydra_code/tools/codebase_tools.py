"""
代码库搜索工具。
"""

import fnmatch
import os
import re
from pathlib import Path
from typing import Any

from ..clients.base import ToolDefinition
from ..codebase.ignore import GitIgnoreMatcher, is_binary_file
from .base import Tool, ToolResult
from .file_tools import _resolve_safe_path, is_within_working_dir

MAX_SEARCH_FILE_SIZE = 1024 * 1024  # 1 MB
MAX_SHOWN_MATCHES = 50
MAX_COUNTED_MATCHES = 500
MAX_PREVIEW_LINE_CHARS = 300

_BINARY_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".svgz",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".mkv", ".flac", ".ogg",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".whl", ".egg",
    ".pyc", ".pyo", ".pyd", ".so", ".dll", ".dylib", ".exe", ".bin", ".o", ".obj",
    ".class", ".jar", ".wasm", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".db", ".sqlite", ".sqlite3", ".ttf", ".otf", ".woff", ".woff2", ".eot",
})


def _clip_line(text: str) -> str:
    """截断过长的预览行，避免单行压缩文件撑爆输出上下文。"""
    stripped = text.rstrip("\r\n")
    if len(stripped) > MAX_PREVIEW_LINE_CHARS:
        return stripped[:MAX_PREVIEW_LINE_CHARS] + "..."
    return stripped


class SearchCodebaseTool(Tool):
    name = "search_code"
    description = "Search for text patterns in code files using regex. Supports directories or a single file path."

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "The regex pattern or text to search for.",
                    },
                    "path": {
                        "type": "string",
                        "description": "The directory or file path to search in. Use '.' for current directory.",
                    },
                    "file_pattern": {
                        "type": "string",
                        "description": "Optional glob pattern to filter files (e.g., '*.py', '*.ts').",
                    },
                },
                "required": ["pattern"],
            },
        )

    def _search_single_file(
        self,
        file_path: Path,
        display_path: str,
        regex: re.Pattern[str],
        results: list[str],
        total_matches: int,
    ) -> tuple[int, bool]:
        """在单个文件中执行正则搜索；返回更新后的 (总命中数, 是否达到计数上限)。"""
        try:
            if file_path.stat().st_size > MAX_SEARCH_FILE_SIZE:
                return total_matches, False
            if file_path.suffix.lower() in _BINARY_EXTENSIONS or is_binary_file(file_path):
                return total_matches, False
            with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except Exception:
            return total_matches, False

        for i, line in enumerate(lines):
            if regex.search(line):
                total_matches += 1
                if len(results) < MAX_SHOWN_MATCHES:
                    start = max(0, i - 2)
                    end = min(len(lines), i + 3)
                    context = []
                    for j in range(start, end):
                        prefix = ">>> " if j == i else "    "
                        context.append(f"{prefix}{j + 1:5d}: {_clip_line(lines[j])}")
                    results.append(f"\n{display_path}:\n" + "\n".join(context))
                if total_matches >= MAX_COUNTED_MATCHES:
                    return total_matches, True
        return total_matches, False

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        pattern = arguments.get("pattern", "")
        search_path = arguments.get("path") or "."
        file_pattern = (arguments.get("file_pattern") or "").strip()

        if not pattern:
            return ToolResult(success=False, output="", error="No pattern provided")

        resolved = _resolve_safe_path(search_path, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        if not path.exists():
            return ToolResult(success=False, output="", error=f"Path not found: {path}")

        try:
            regex = re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            try:
                regex = re.compile(re.escape(pattern), re.IGNORECASE)
            except re.error:
                return ToolResult(success=False, output="", error=f"Invalid regex: {e}")

        base = Path(working_dir).resolve()
        results: list[str] = []
        total_matches = 0
        capped = False

        try:
            if path.is_file():
                try:
                    display_path = str(path.relative_to(base))
                except ValueError:
                    display_path = path.name
                total_matches, capped = self._search_single_file(
                    path, display_path, regex, results, total_matches
                )
            else:
                matcher = GitIgnoreMatcher(base)
                for root, dirs, files in os.walk(path):
                    root_path = Path(root)
                    kept_dirs = []
                    for d in dirs:
                        dir_path = root_path / d
                        if dir_path.is_symlink() and not is_within_working_dir(dir_path, base):
                            continue
                        rel_dir_base = dir_path.relative_to(base).as_posix()
                        if matcher.is_ignored(rel_dir_base, is_dir=True):
                            continue
                        kept_dirs.append(d)
                    dirs[:] = kept_dirs

                    for file_name in files:
                        file_path = root_path / file_name
                        if file_path.is_symlink() and not is_within_working_dir(file_path, base):
                            continue
                        rel_base = file_path.relative_to(base).as_posix()
                        if matcher.is_ignored(rel_base, is_dir=False):
                            continue
                        rel_posix = file_path.relative_to(path).as_posix()
                        if file_pattern:
                            if not (
                                fnmatch.fnmatch(file_name, file_pattern)
                                or fnmatch.fnmatch(rel_posix, file_pattern)
                            ):
                                continue
                        display_path = str(file_path.relative_to(path))
                        total_matches, capped = self._search_single_file(
                            file_path, display_path, regex, results, total_matches
                        )
                        if capped:
                            break
                    if capped:
                        break

            if not results:
                return ToolResult(success=True, output="No matches found.")

            output = "\n".join(results)
            if total_matches > MAX_SHOWN_MATCHES:
                suffix = "+" if capped else ""
                output += (
                    f"\n\n[... 共找到 {total_matches}{suffix} 处匹配，仅显示前 {MAX_SHOWN_MATCHES} 处，"
                    "请缩小 path、file_pattern 或 pattern 范围]"
                )
            return ToolResult(success=True, output=output)
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot search in {path}",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))
