"""
代码库搜索工具。
"""

import asyncio
import base64
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from ..clients.base import ToolDefinition
from ..codebase.encoding import decode_preview, detect_text_encoding
from ..codebase.ignore import GitIgnoreMatcher, is_binary_file
from ..security import (
    build_isolated_python_env,
    get_trusted_subprocess_cwd,
    is_reparse_or_symlink,
    resolve_trusted_executable,
)
from .base import Tool, ToolResult, _is_sensitive_file_path, _targets_sensitive_file
from .file_tools import _resolve_safe_path, is_within_working_dir

MAX_SEARCH_FILE_SIZE = 1024 * 1024  # 1 MB
MAX_SHOWN_MATCHES = 50
MAX_MAX_MATCHES = 200
MAX_COUNTED_MATCHES = 500
MAX_PREVIEW_LINE_CHARS = 300
MAX_REGEX_PATTERN_CHARS = 1000
MAX_REGEX_LINE_CHARS = 65_536
MAX_PYTHON_SEARCH_FILES = 5000
PYTHON_SEARCH_TIMEOUT_SECONDS = 10.0
RIPGREP_SEARCH_TIMEOUT_SECONDS = 30.0
_REGEX_META_RE = re.compile(r"[.^$*+?{}\[\]\\|()]")

_PY_REGEX_SEARCH_WORKER = r"""
import json
import re
import sys
import time


def clip_line(text, max_chars):
    stripped = text.rstrip("\r\n")
    if len(stripped) > max_chars:
        return stripped[:max_chars] + "..."
    return stripped


def main():
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    pattern = payload["pattern"]
    files = payload["files"]
    offset = int(payload["offset"])
    max_matches = int(payload["max_matches"])
    max_counted = int(payload["max_counted"])
    max_line_chars = int(payload["max_line_chars"])
    max_preview_chars = int(payload["max_preview_chars"])
    timeout_seconds = float(payload["timeout_seconds"])

    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        sys.stdout.buffer.write(json.dumps({"invalid_regex": True, "error": str(exc)}).encode("utf-8"))
        return

    deadline = time.monotonic() + timeout_seconds
    results = []
    total_matches = 0
    capped = False

    for file_str, display_path, encoding in files:
        if time.monotonic() >= deadline:
            sys.stdout.buffer.write(json.dumps({"timeout": True}).encode("utf-8"))
            return
        try:
            with open(file_str, "r", encoding=encoding, errors="replace") as f:
                lines = f.readlines()
        except Exception:
            continue

        for i, line in enumerate(lines):
            if time.monotonic() >= deadline:
                sys.stdout.buffer.write(json.dumps({"timeout": True}).encode("utf-8"))
                return
            if regex.search(line[:max_line_chars]):
                if offset <= total_matches and len(results) < max_matches:
                    start = max(0, i - 2)
                    end = min(len(lines), i + 3)
                    context = []
                    for j in range(start, end):
                        prefix = ">>> " if j == i else "    "
                        context.append(f"{prefix}{j + 1:5d}: {clip_line(lines[j], max_preview_chars)}")
                    results.append(f"\n{display_path}:\n" + "\n".join(context))
                total_matches += 1
                if total_matches >= max_counted:
                    capped = True
                    break
        if capped:
            break

    sys.stdout.buffer.write(
        json.dumps({"results": results, "total_matches": total_matches, "capped": capped}).encode("utf-8")
    )


main()
"""


def _find_trusted_rg(working_dir: str, extra_untrusted_dirs: tuple[Path, ...] = ()) -> Optional[str]:
    resolved = resolve_trusted_executable(
        "rg",
        working_dir=working_dir,
        extra_untrusted_dirs=extra_untrusted_dirs,
        win_exts=(".exe", ".com"),
    )
    return str(resolved) if resolved is not None else None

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


def _format_rg_file_blocks(
    display_path: str,
    match_lines: list[int],
    line_texts: dict[int, str],
    offset: int,
    max_matches: int,
    total_matches: int,
    results: list[str],
) -> tuple[int, bool]:
    """将单个文件的 ripgrep 事件组装为带上下文的命中块并按 offset/max_matches 分页。"""
    for line_no in match_lines:
        if offset <= total_matches and len(results) < max_matches:
            context = []
            for j in range(line_no - 2, line_no + 3):
                if j in line_texts:
                    prefix = ">>> " if j == line_no else "    "
                    context.append(f"{prefix}{j:5d}: {_clip_line(line_texts[j])}")
            results.append(f"\n{display_path}:\n" + "\n".join(context))
        total_matches += 1
        if total_matches >= MAX_COUNTED_MATCHES:
            return total_matches, True
    return total_matches, False


class SearchCodebaseTool(Tool):
    name = "search_code"
    description = (
        "Search for text patterns in code files using regex (prefers ripgrep when installed, "
        "falls back to Python scan). Prefer this over shell grep/findstr/Select-String. "
        "Supports pagination via offset and max_matches."
    )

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
                    "max_matches": {
                        "type": "integer",
                        "description": "Maximum matches to return (default 50, max 200).",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Number of initial matches to skip for pagination (default 0).",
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
        *,
        offset: int = 0,
        max_matches: int = MAX_SHOWN_MATCHES,
    ) -> tuple[int, bool]:
        """在单个文件中执行正则搜索；返回更新后的 (总命中数, 是否达到计数上限)。"""
        try:
            if file_path.stat().st_size > MAX_SEARCH_FILE_SIZE:
                return total_matches, False
            if file_path.suffix.lower() in _BINARY_EXTENSIONS or is_binary_file(file_path):
                return total_matches, False
            encoding, _ = detect_text_encoding(file_path)
            with open(file_path, "r", encoding=encoding, errors="replace") as f:
                lines = f.readlines()
        except Exception:
            return total_matches, False

        for i, line in enumerate(lines):
            if regex.search(line):
                if offset <= total_matches and len(results) < max_matches:
                    start = max(0, i - 2)
                    end = min(len(lines), i + 3)
                    context = []
                    for j in range(start, end):
                        prefix = ">>> " if j == i else "    "
                        context.append(f"{prefix}{j + 1:5d}: {_clip_line(lines[j])}")
                    results.append(f"\n{display_path}:\n" + "\n".join(context))
                total_matches += 1
                if total_matches >= MAX_COUNTED_MATCHES:
                    return total_matches, True
        return total_matches, False

    async def _search_with_ripgrep(
        self,
        rg_bin: str,
        pattern: str,
        target: Path,
        base: Path,
        file_pattern: str,
        offset: int,
        max_matches: int,
    ) -> Optional[tuple[list[str], int, bool]]:
        """优先调用 ripgrep 执行高速搜索；失败或不支持语法时返回 None 交由 Python 回退。"""
        cmd = [
            rg_bin, "--json", "-i", "-C", "2",
            "--max-filesize", "1M",
            "--no-follow", "--no-require-git",
            "--glob", "!.git", "--glob", "!.venv",
            "--glob", "!node_modules", "--glob", "!__pycache__",
        ]
        if file_pattern:
            cmd.extend(["--glob", file_pattern])
        cmd.extend(["--", pattern, str(target)])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                cwd=str(base),
                limit=4 * 1024 * 1024,
            )
        except OSError:
            return None

        results: list[str] = []
        total_matches = 0
        capped = False
        cur_file: Optional[Path] = None
        cur_display = ""
        cur_match_lines: list[int] = []
        cur_line_texts: dict[int, str] = {}
        skip_sensitive_in_dir = target.is_dir()

        def _flush_file() -> None:
            nonlocal total_matches, capped, cur_file, cur_display, cur_match_lines, cur_line_texts
            if cur_file is not None and cur_match_lines and not capped:
                is_sensitive = skip_sensitive_in_dir and _targets_sensitive_file(str(cur_file), str(base))
                if not is_sensitive and is_within_working_dir(cur_file, base):
                    total_matches, capped = _format_rg_file_blocks(
                        cur_display, cur_match_lines, cur_line_texts,
                        offset, max_matches, total_matches, results,
                    )
            cur_file = None
            cur_display = ""
            cur_match_lines = []
            cur_line_texts = {}

        try:
            assert proc.stdout is not None
            deadline = asyncio.get_running_loop().time() + RIPGREP_SEARCH_TIMEOUT_SECONDS
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                except ValueError:
                    # 单行超过 4MB 时丢弃剩余字节直到换行，避免中断整个搜索
                    while True:
                        rem = deadline - asyncio.get_running_loop().time()
                        if rem <= 0:
                            raise asyncio.TimeoutError
                        try:
                            chunk = await asyncio.wait_for(proc.stdout.readuntil(b"\n"), timeout=rem)
                            break
                        except asyncio.LimitOverrunError as exc:
                            await asyncio.wait_for(proc.stdout.readexactly(exc.consumed), timeout=rem)
                        except asyncio.IncompleteReadError:
                            chunk = b""
                            break
                    if not chunk:
                        break
                    continue
                if not raw_line:
                    break
                try:
                    event = json.loads(raw_line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                ev_type = event.get("type")
                data = event.get("data") or {}
                if ev_type == "begin":
                    _flush_file()
                    path_obj = data.get("path") or {}
                    raw_path = path_obj.get("text")
                    if not raw_path and path_obj.get("bytes"):
                        try:
                            raw_path = decode_preview(base64.b64decode(path_obj["bytes"]))
                        except (ValueError, TypeError):
                            raw_path = None
                    if raw_path:
                        p = Path(raw_path)
                        cur_file = p if p.is_absolute() else (base / p)
                        try:
                            rel_root = base if target.is_file() else target
                            cur_display = str(cur_file.relative_to(rel_root))
                        except ValueError:
                            cur_display = cur_file.name
                elif ev_type in ("match", "context") and cur_file is not None:
                    line_no = data.get("line_number")
                    lines_obj = data.get("lines") or {}
                    text = lines_obj.get("text")
                    if text is None and lines_obj.get("bytes"):
                        try:
                            text = decode_preview(base64.b64decode(lines_obj["bytes"]))
                        except (ValueError, TypeError):
                            text = ""
                    if text is None:
                        text = ""
                    if isinstance(line_no, int):
                        cur_line_texts[line_no] = text
                        if ev_type == "match":
                            cur_match_lines.append(line_no)
                elif ev_type == "end":
                    _flush_file()
                    if capped:
                        break
            _flush_file()
            if capped and proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            exit_code = await proc.wait()
        except Exception:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:
                    pass
            return None

        if not capped and exit_code not in (0, 1):
            return None
        # 非 ASCII 关键词在 rg 下零命中时回退 Python 探测以兼顾无 BOM 的 GBK/GB18030 中文文件
        if total_matches == 0 and any(ord(ch) > 127 for ch in pattern):
            return None
        return results, total_matches, capped

    def _collect_python_search_candidates(
        self,
        path: Path,
        base: Path,
        file_pattern: str,
    ) -> list[tuple[str, str, str]]:
        """在父进程完成工作区边界、重解析点、忽略规则与二进制过滤，返回候选文件清单。"""
        candidates: list[tuple[str, str, str]] = []

        def _try_add(file_path: Path, display_path: str) -> None:
            try:
                if file_path.stat().st_size > MAX_SEARCH_FILE_SIZE:
                    return
                if file_path.suffix.lower() in _BINARY_EXTENSIONS or is_binary_file(file_path):
                    return
                encoding, _ = detect_text_encoding(file_path)
            except OSError:
                return
            candidates.append((str(file_path), display_path, encoding))

        if path.is_file():
            if is_reparse_or_symlink(path) and not is_within_working_dir(path, base):
                return []
            if not is_within_working_dir(path, base):
                return []
            try:
                display_path = str(path.relative_to(base))
            except ValueError:
                display_path = path.name
            _try_add(path, display_path)
            return candidates

        matcher = GitIgnoreMatcher(base)
        for root, dirs, files in os.walk(path):
            root_path = Path(root)
            kept_dirs = []
            for d in dirs:
                dir_path = root_path / d
                if (is_reparse_or_symlink(dir_path) and not is_within_working_dir(dir_path, base)) or not is_within_working_dir(dir_path, base):
                    continue
                rel_dir_base = dir_path.relative_to(base).as_posix()
                if matcher.is_ignored(rel_dir_base, is_dir=True):
                    continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs

            for file_name in files:
                file_path = root_path / file_name
                if (is_reparse_or_symlink(file_path) and not is_within_working_dir(file_path, base)) or not is_within_working_dir(file_path, base):
                    continue
                if _is_sensitive_file_path(file_name) or _targets_sensitive_file(str(file_path), str(base)):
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
                _try_add(file_path, display_path)
                if len(candidates) >= MAX_PYTHON_SEARCH_FILES:
                    return candidates
        return candidates

    def _search_python_literal_sync(
        self,
        pattern: str,
        candidates: list[tuple[str, str, str]],
        offset: int,
        max_matches: int,
        timeout_seconds: float,
    ) -> tuple[list[str], int, bool] | str:
        """无正则元字符或非法正则回退时采用线性子串搜索，避免回溯开销。"""
        needle = pattern.lower()
        deadline = time.monotonic() + timeout_seconds
        results: list[str] = []
        total_matches = 0
        capped = False

        for file_str, display_path, encoding in candidates:
            if time.monotonic() >= deadline:
                return "搜索超时：超出执行预算，请缩小搜索范围。"
            try:
                with open(file_str, "r", encoding=encoding, errors="replace") as f:
                    lines = f.readlines()
            except Exception:
                continue
            for i, line in enumerate(lines):
                if (i & 255) == 0 and time.monotonic() >= deadline:
                    return "搜索超时：超出执行预算，请缩小搜索范围。"
                if needle in line.lower():
                    if offset <= total_matches and len(results) < max_matches:
                        start = max(0, i - 2)
                        end = min(len(lines), i + 3)
                        context = []
                        for j in range(start, end):
                            prefix = ">>> " if j == i else "    "
                            context.append(f"{prefix}{j + 1:5d}: {_clip_line(lines[j])}")
                        results.append(f"\n{display_path}:\n" + "\n".join(context))
                    total_matches += 1
                    if total_matches >= MAX_COUNTED_MATCHES:
                        capped = True
                        break
            if capped:
                break
        return results, total_matches, capped

    async def _search_python_regex_isolated(
        self,
        pattern: str,
        candidates: list[tuple[str, str, str]],
        offset: int,
        max_matches: int,
    ) -> tuple[list[str], int, bool] | str:
        """在隔离子进程中运行 Python 正则匹配，超时后强杀子进程以保护主进程。"""
        timeout_seconds = max(0.05, float(PYTHON_SEARCH_TIMEOUT_SECONDS))
        if not candidates:
            return [], 0, False
        if not _REGEX_META_RE.search(pattern):
            return await asyncio.to_thread(
                self._search_python_literal_sync,
                pattern, candidates, offset, max_matches, timeout_seconds,
            )

        payload = json.dumps({
            "pattern": pattern,
            "files": candidates,
            "offset": offset,
            "max_matches": max_matches,
            "max_counted": MAX_COUNTED_MATCHES,
            "max_line_chars": MAX_REGEX_LINE_CHARS,
            "max_preview_chars": MAX_PREVIEW_LINE_CHARS,
            "timeout_seconds": timeout_seconds,
        }).encode("utf-8")

        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.DEVNULL,
            "cwd": get_trusted_subprocess_cwd(),
            "env": build_isolated_python_env(),
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", "-c", _PY_REGEX_SEARCH_WORKER, **kwargs
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(payload), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:
                    pass
            return "搜索超时：正则表达式匹配超出执行预算，请简化表达式或缩小搜索范围。"
        except asyncio.CancelledError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:
                    pass
            raise

        if proc.returncode != 0 or not stdout:
            return "Regex search worker failed."
        try:
            outcome = json.loads(stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return "Regex search worker returned invalid output."
        if outcome.get("timeout"):
            return "搜索超时：正则表达式匹配超出执行预算，请简化表达式或缩小搜索范围。"
        if outcome.get("invalid_regex"):
            return await asyncio.to_thread(
                self._search_python_literal_sync,
                pattern, candidates, offset, max_matches, timeout_seconds,
            )
        if outcome.get("error"):
            return f"Invalid regex: {outcome['error']}"
        return (
            list(outcome.get("results") or []),
            int(outcome.get("total_matches") or 0),
            bool(outcome.get("capped")),
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        pattern = arguments.get("pattern", "")
        search_path = arguments.get("path") or "."
        file_pattern = (arguments.get("file_pattern") or "").strip()

        raw_max = arguments.get("max_matches")
        try:
            max_matches = int(raw_max) if raw_max is not None else MAX_SHOWN_MATCHES
        except (TypeError, ValueError):
            max_matches = MAX_SHOWN_MATCHES
        max_matches = max(1, min(MAX_MAX_MATCHES, max_matches))

        raw_offset = arguments.get("offset")
        try:
            offset = int(raw_offset) if raw_offset is not None else 0
        except (TypeError, ValueError):
            offset = 0
        offset = max(0, offset)

        if not pattern:
            return ToolResult(success=False, output="", error="No pattern provided")
        if len(pattern) > MAX_REGEX_PATTERN_CHARS:
            return ToolResult(
                success=False,
                output="",
                error=f"搜索模式过长（超过 {MAX_REGEX_PATTERN_CHARS} 字符），请缩短表达式。",
            )

        resolved = _resolve_safe_path(search_path, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        if not path.exists():
            return ToolResult(success=False, output="", error=f"Path not found: {path}")

        base = Path(working_dir).resolve()
        results: list[str] = []
        total_matches = 0
        capped = False

        try:
            extra_untrusted = (base, path if path.is_dir() else path.parent)
            rg_bin = _find_trusted_rg(working_dir, extra_untrusted)
            rg_outcome: Optional[tuple[list[str], int, bool]] = None
            if rg_bin:
                use_rg = True
                if path.is_file():
                    enc, _ = await asyncio.to_thread(detect_text_encoding, path)
                    use_rg = enc in ("utf-8", "utf-8-sig")
                if use_rg:
                    rg_outcome = await self._search_with_ripgrep(
                        rg_bin, pattern, path, base, file_pattern, offset, max_matches
                    )

            if rg_outcome is not None:
                results, total_matches, capped = rg_outcome
            else:
                candidates = await asyncio.to_thread(
                    self._collect_python_search_candidates, path, base, file_pattern
                )
                py_outcome = await self._search_python_regex_isolated(
                    pattern, candidates, offset, max_matches
                )
                if isinstance(py_outcome, str):
                    return ToolResult(success=False, output="", error=py_outcome)
                results, total_matches, capped = py_outcome

            if not results:
                if total_matches > 0 and offset >= total_matches:
                    return ToolResult(
                        success=True,
                        output=f"No matches at offset={offset} (total matches: {total_matches}).",
                    )
                return ToolResult(success=True, output="No matches found.")

            output = "\n".join(results)
            if total_matches > offset + len(results):
                suffix = "+" if capped else ""
                next_offset = offset + len(results)
                if offset == 0:
                    output += (
                        f"\n\n[... 共找到 {total_matches}{suffix} 处匹配，仅显示前 {len(results)} 处"
                        f"（可传 offset={next_offset} 翻页，或缩小 path、file_pattern 或 pattern 范围）]"
                    )
                else:
                    output += (
                        f"\n\n[... 共找到 {total_matches}{suffix} 处匹配，当前显示第 {offset + 1}-{next_offset} 处"
                        f"（可传 offset={next_offset} 继续翻页）]"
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
