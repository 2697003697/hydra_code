"""
文件操作工具集。
"""

import asyncio
import codecs
import difflib
import hashlib
import os
import re
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Optional

from ..clients.base import ToolDefinition
from ..codebase.encoding import detect_text_encoding
from ..codebase.ignore import GitIgnoreMatcher, _translate_glob_char_class, is_binary_file
from ..security import (
    is_reparse_or_symlink,
    remove_reparse_or_file,
    validate_path_ancestors_under_root,
)
from .base import FileWriteGuard, FileWriteTool, Tool, ToolResult

MAX_LINE_CHARS = 4000
MAX_READ_OUTPUT_CHARS = 7800
MAX_COUNTED_BYTES = 2 * 1024 * 1024
MAX_COLLECTED_FILE_MATCHES = 1000
MAX_COUNTED_FILE_MATCHES = 5000

_EXTRA_READ_LOCK = threading.Lock()
_EXTRA_READ_DIRS: set[Path] = set()
_EXTRA_READ_UNSET = object()
_ACTIVE_EXTRA_READ_DIR: ContextVar[Any] = ContextVar(
    "hydra_active_extra_read_dir", default=_EXTRA_READ_UNSET
)


@contextmanager
def use_extra_read_dir(path: Optional[Path]):
    """在当前异步上下文内限定 read_file 允许访问的落盘临时目录，避免跨会话串读。"""
    resolved: Optional[Path] = None
    if path is not None:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = None
    token = _ACTIVE_EXTRA_READ_DIR.set(resolved)
    try:
        yield
    finally:
        _ACTIVE_EXTRA_READ_DIR.reset(token)


def register_extra_read_dir(path: Path) -> None:
    """登记允许 read_file 只读访问的会话临时目录（如超长工具输出落盘目录）。"""
    try:
        resolved = path.resolve()
    except OSError:
        return
    with _EXTRA_READ_LOCK:
        _EXTRA_READ_DIRS.add(resolved)


def unregister_extra_read_dir(path: Path) -> None:
    """移除已登记的只读临时目录。"""
    try:
        resolved = path.resolve()
    except OSError:
        return
    with _EXTRA_READ_LOCK:
        _EXTRA_READ_DIRS.discard(resolved)


def _atomic_write_text(
    path: Path, content: str, encoding: str = "utf-8", *, guard: Optional[FileWriteGuard] = None
) -> bool:
    """先在内存中编码再经同目录临时文件原子替换目标，返回是否执行了实际写入。"""
    data = content.encode(encoding)
    if guard and guard.digest is not None and hashlib.sha256(data).hexdigest() == guard.digest:
        # 同内容重写也要复核审批时的快照，但无需替换文件或改变时间戳。
        guard.verify(path)
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if guard:
            guard.verify(path)
        os.replace(tmp_path, path)
        return True
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _glob_pattern_to_regex(pattern: str) -> re.Pattern[str]:
    """将常见文件搜索 glob（支持 *、?、**）编译为正则表达式。"""
    normalized = pattern.replace("\\", "/").strip("/")
    parts: list[str] = []
    i = 0
    length = len(normalized)
    while i < length:
        ch = normalized[i]
        if ch == "*":
            if i + 1 < length and normalized[i + 1] == "*":
                if i + 2 < length and normalized[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch == "[":
            piece, i = _translate_glob_char_class(normalized, i)
            parts.append(piece)
        else:
            parts.append(re.escape(ch))
            i += 1
    flags = re.IGNORECASE if os.name == "nt" else 0
    try:
        return re.compile("^" + "".join(parts) + "$", flags)
    except re.error:
        return re.compile("^" + re.escape(normalized) + "$", flags)


def _match_glob(rel_posix: str, regex: re.Pattern[str]) -> bool:
    """匹配相对 POSIX 路径是否符合搜索模式。"""
    return bool(regex.match(rel_posix.replace("\\", "/").strip("/")))


def is_within_working_dir(path: Path, base: Path) -> bool:
    """判断路径解析真实位置后是否仍位于工作目录之内。"""
    try:
        resolved = path.resolve()
        resolved_base = base.resolve()
        return resolved == resolved_base or resolved_base in resolved.parents
    except OSError:
        return False


def _resolve_safe_path(file_path: str, working_dir: str, *, allow_extra_read: bool = False) -> Path | str:
    """解析文件路径并校验其位于工作目录之内。
    成功返回规范化后的 Path，越界时返回错误说明。"""
    path = Path(file_path)
    if not path.is_absolute():
        path = Path(working_dir) / file_path
    path = path.resolve()
    base = Path(working_dir).resolve()
    if base in path.parents or path == base:
        return path
    if allow_extra_read:
        scoped = _ACTIVE_EXTRA_READ_DIR.get()
        if scoped is not _EXTRA_READ_UNSET:
            if scoped is not None and scoped in path.parents:
                return path
        else:
            with _EXTRA_READ_LOCK:
                extra_dirs = tuple(_EXTRA_READ_DIRS)
            for extra in extra_dirs:
                if extra in path.parents:
                    return path
    return f"Path traversal denied: {file_path} is outside working directory"


def _resolve_safe_link_path(file_path: str, working_dir: str) -> Path | str:
    """校验父目录位于工作区内，但保留末级符号链接本身不解引用。"""
    raw = Path(file_path)
    if raw.name in ("", ".", ".."):
        return _resolve_safe_path(file_path, working_dir)
    if not raw.is_absolute():
        raw = Path(working_dir) / raw
    try:
        base = Path(working_dir).resolve()
        parent = raw.parent.resolve()
        if parent != base and base not in parent.parents:
            return f"Path traversal denied: {file_path} is outside working directory"
        entry = parent / raw.name
        if is_reparse_or_symlink(entry):
            return entry
        resolved = entry.resolve()
        if resolved == base or base in resolved.parents:
            return resolved
    except OSError as exc:
        return str(exc)
    return f"Path traversal denied: {file_path} is outside working directory"


def resolve_copy_target(source: str, destination: str, working_dir: str) -> tuple[Path, Path, bool] | str:
    """统一计算 copy_file 的有效目标路径并校验祖先链与末级非重解析点。"""
    src_resolved = _resolve_safe_path(source, working_dir)
    if isinstance(src_resolved, str):
        return src_resolved
    dst_resolved = _resolve_safe_path(destination, working_dir)
    if isinstance(dst_resolved, str):
        return dst_resolved

    base = Path(working_dir).resolve()
    raw_dst = Path(destination)
    if not raw_dst.is_absolute():
        raw_dst = base / raw_dst
    if raw_dst.is_relative_to(base):
        raw_dst_err = validate_path_ancestors_under_root(raw_dst, base, allow_leaf_symlink=False)
        if raw_dst_err:
            return raw_dst_err

    if src_resolved.exists() and src_resolved.is_file():
        actual_dst = (
            dst_resolved / src_resolved.name
            if dst_resolved.exists() and dst_resolved.is_dir()
            else dst_resolved
        )
        dst_err = validate_path_ancestors_under_root(actual_dst, base, allow_leaf_symlink=False)
        if dst_err:
            return dst_err
        return src_resolved, actual_dst, True

    dst_err = validate_path_ancestors_under_root(dst_resolved, base, allow_leaf_symlink=False)
    if dst_err:
        return dst_err
    return src_resolved, dst_resolved, False


class ReadFileTool(Tool):
    name = "read_file"
    description = (
        "Read file contents using offset and limit. "
        "Prefer this over shell commands (cat/Get-Content). "
        "Always read existing files before calling edit_file or overwriting with write_file."
    )

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path to the file (relative to working directory or absolute).",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "The line number to start reading from (1-indexed). Default is 1. Use offset > 1 to read from middle of file.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of lines to read. Default is 500. Larger values may cause issues. Use offset to read more.",
                    },
                },
                "required": ["file_path"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        return await asyncio.to_thread(self._execute_sync, arguments, working_dir)

    def _execute_sync(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        file_path = arguments.get("file_path", "")
        if not file_path:
            file_path = arguments.get("path", "")

        raw_offset = arguments.get("offset")
        offset = max(1, int(raw_offset)) if raw_offset is not None else 1
        raw_limit = arguments.get("limit")
        limit = max(1, int(raw_limit)) if raw_limit is not None else 500

        resolved = _resolve_safe_path(file_path, working_dir, allow_extra_read=True)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        if not path.exists():
            return ToolResult(success=False, output="", error=f"File not found: {path}")

        if not path.is_file():
            return ToolResult(success=False, output="", error=f"Not a file: {path}")

        if is_binary_file(path):
            size = path.stat().st_size
            return ToolResult(
                success=False,
                output="",
                error=f"Binary file detected ({size:,} bytes): {path}. Cannot read binary file as text.",
            )

        try:
            encoding, err_mode = detect_text_encoding(path)
            attempts: list[tuple[str, str]] = [(encoding, err_mode)]
            if err_mode == "strict":
                if encoding.lower() not in ("gb18030", "gbk", "cp936"):
                    attempts.append(("gb18030", "strict"))
                attempts.append(("utf-8", "replace"))

            start = max(0, offset - 1)
            end = start + limit
            total_lines = 0
            selected_lines: list[tuple[int, str]] = []
            used_chars = 0
            budget_stopped = False
            used_encoding, used_err_mode = encoding, err_mode

            for try_enc, try_err in attempts:
                total_lines = 0
                lines_capped = False
                selected_lines = []
                used_chars = 0
                previous_start = 0
                previous_chars = 0
                budget_stopped = False
                file_size = path.stat().st_size
                try:
                    with open(path, "r", encoding=try_enc, errors=try_err) as f:
                        i = 0
                        while True:
                            chunk = f.readline(MAX_LINE_CHARS + 1)
                            if not chunk:
                                break
                            ended = chunk.endswith("\n")
                            raw_len = len(chunk.rstrip("\r\n"))
                            if not ended and len(chunk) > MAX_LINE_CHARS:
                                while True:
                                    extra = f.readline(65536)
                                    if not extra:
                                        break
                                    if extra.endswith("\n"):
                                        raw_len += len(extra.rstrip("\r\n"))
                                        ended = True
                                        break
                                    raw_len += len(extra)
                            total_lines = i + 1
                            if i >= end:
                                break
                            if raw_len > MAX_LINE_CHARS:
                                newline = "\n" if ended else ""
                                display_line = (
                                    f"{chunk[:MAX_LINE_CHARS]}...[该行共 {raw_len} 字符，已截断]{newline}"
                                )
                            else:
                                display_line = chunk

                            prefix = f"{i + 1:6d}\t"
                            line_chars = len(prefix) + len(display_line)
                            if i < start:
                                # 跳过前文时按相同的行数和字符预算重建页界，无需重新读取文件。
                                if i - previous_start >= limit or previous_chars + line_chars > MAX_READ_OUTPUT_CHARS:
                                    previous_start = i
                                    previous_chars = 0
                                previous_chars += line_chars
                            elif selected_lines and used_chars + line_chars > MAX_READ_OUTPUT_CHARS:
                                budget_stopped = True
                                i += 1
                                break
                            else:
                                selected_lines.append((i, prefix + display_line))
                                used_chars += line_chars
                            i += 1
                        if i >= end or budget_stopped:
                            if file_size <= MAX_COUNTED_BYTES:
                                for _ in f:
                                    total_lines += 1
                            else:
                                counted_chars = 0
                                saw_tail_text = False
                                last_char = ""
                                while True:
                                    if counted_chars >= MAX_COUNTED_BYTES:
                                        lines_capped = True
                                        break
                                    rem_chunk = f.read(65536)
                                    if not rem_chunk:
                                        if saw_tail_text and last_char != "\n":
                                            total_lines += 1
                                        break
                                    saw_tail_text = True
                                    last_char = rem_chunk[-1]
                                    total_lines += rem_chunk.count("\n")
                                    counted_chars += len(rem_chunk)
                    used_encoding, used_err_mode = try_enc, try_err
                    break
                except UnicodeDecodeError:
                    continue

            next_offset = start + len(selected_lines) + 1
            has_more = budget_stopped or lines_capped or (end < total_lines)
            has_prev = start > 0 and total_lines > 0

            output = "".join(formatted for _, formatted in selected_lines)
            total_label = f"{total_lines}+" if lines_capped else str(total_lines)

            if selected_lines:
                info_parts = [f"第 {start + 1}-{start + len(selected_lines)} 行 / 共 {total_label} 行"]
            else:
                info_parts = [f"共 {total_label} 行（offset={offset} 超出范围）"]
            if used_err_mode == "replace":
                info_parts.append("编码: utf-8(含无法解码字符)")
            elif used_encoding not in ("utf-8", "utf-8-sig"):
                info_parts.append(f"编码: {used_encoding}")
            if has_prev:
                info_parts.append(f"上一页: offset={previous_start + 1}")
            if has_more:
                info_parts.append(f"下一页: offset={next_offset}")

            output += f"\n\n[{', '.join(info_parts)}]"

            return ToolResult(
                success=True,
                output=output,
                metadata={
                    "read_path": str(path),
                    "read_range": (start + 1, next_offset - 1) if selected_lines else (0, 0),
                },
            )
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot read {path}\nThe file may be locked or you don't have read access.",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))


class WriteFileTool(FileWriteTool):
    name = "write_file"
    description = (
        "Create a new file or overwrite an entire existing file. "
        "Prefer edit_file for localized changes; read existing non-empty files first. "
        "Always provide both file_path and content (do not use shell redirection)."
    )

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Target file path (relative to working directory or absolute), NOT a directory.",
                    },
                    "content": {
                        "type": "string",
                        "description": "The content to write to the file.",
                    },
                },
                "required": ["file_path", "content"],
            },
        )

    def _execute_sync(
        self, arguments: dict[str, Any], working_dir: str, *, guard: Optional[FileWriteGuard] = None
    ) -> ToolResult:
        file_path = arguments.get("file_path", "")
        if not file_path:
            file_path = arguments.get("path", "")

        if not isinstance(file_path, str) or not file_path.strip():
            return ToolResult(
                success=False,
                output="",
                error="No file path provided. Please specify a file path, not a directory.",
            )

        if "content" not in arguments or arguments["content"] is None:
            return ToolResult(
                success=False,
                output="",
                error="No content provided. Provide 'content' (use '' to create an empty file).",
            )
        content = arguments["content"]
        if not isinstance(content, str):
            return ToolResult(
                success=False,
                output="",
                error="content must be a string.",
            )

        resolved = _resolve_safe_path(file_path, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        if path.is_dir():
            return ToolResult(
                success=False,
                output="",
                error=f"Path is a directory, not a file: {path}\nPlease specify a file path like: {path}/filename.html",
            )

        try:
            existed_before = path.exists()
            changed = _atomic_write_text(path, content, guard=guard)

            return ToolResult(
                success=True,
                output=f"Successfully wrote to file: {path}" if changed else f"File unchanged: {path}",
                metadata={"created": not existed_before, "changed": changed},
            )
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot write to {path}\nThe file may be locked, read-only, or you don't have write access to this directory.",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))


def _parse_edit_spec(entry: dict[str, Any], *, prefix: str = "") -> tuple[str, str, bool] | str:
    """严格校验单段编辑参数，返回 (old_content, new_content, replace_all) 或错误文本。"""
    if "old_content" in entry:
        old_content = entry["old_content"]
    elif "old_str" in entry:
        old_content = entry["old_str"]
    else:
        return f"Missing required parameter: {prefix}old_content."
    if not isinstance(old_content, str):
        return f"{prefix}old_content must be a string."
    if not old_content:
        return f"{prefix}old_content is empty. Provide the exact content to find and replace."

    if "new_content" in entry:
        new_content = entry["new_content"]
    elif "new_str" in entry:
        new_content = entry["new_str"]
    else:
        return f'Missing required parameter: {prefix}new_content. Pass an empty string "" explicitly to delete matched content.'
    if not isinstance(new_content, str):
        return f'{prefix}new_content must be a string. Pass an empty string "" explicitly to delete matched content.'

    if "replace_all" in entry:
        replace_all = entry["replace_all"]
        if not isinstance(replace_all, bool):
            return f"{prefix}replace_all must be a boolean (true or false)."
    else:
        replace_all = False
    return old_content, new_content, replace_all


def _find_near_match_hint(content: str, old_content: str, path: Path) -> str:
    """在 edit_file 匹配失败时快速定位近似行号与片段，给出可直接执行的 read_file 指引。"""
    lines = content.splitlines()
    old_lines = old_content.splitlines()
    if not lines or not old_lines:
        return f"建议先调用 read_file(file_path=\"{path}\") 确认最新内容。"

    win = len(old_lines)
    non_empty_old = [ln.strip() for ln in old_lines if ln.strip()]
    anchor = non_empty_old[0] if non_empty_old else old_lines[0].strip()
    norm_old_block = "\n".join(ln.strip() for ln in old_lines)

    candidate_starts: list[int] = []
    if anchor:
        probe = anchor[:24].lower()
        for idx, line in enumerate(lines):
            if probe and probe in line.lower():
                candidate_starts.append(idx)
                if len(candidate_starts) >= 40:
                    break
    if not candidate_starts:
        step = max(1, (len(lines) - win + 1) // 60)
        candidate_starts = list(range(0, max(1, len(lines) - win + 1), step))[:60]

    best_ratio = 0.0
    best_start = 0
    best_end = min(len(lines), win)
    for start in candidate_starts:
        end = min(len(lines), start + max(1, win))
        candidate_block = "\n".join(ln.strip() for ln in lines[start:end])
        ratio = difflib.SequenceMatcher(None, norm_old_block, candidate_block).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = start
            best_end = end

    if best_ratio < 0.45:
        return (
            f"未找到近似片段。请先调用 search_code 或 read_file(file_path=\"{path}\") 核对实际内容后重试。"
        )

    line_start = best_start + 1
    line_end = max(line_start, best_end)
    preview_lines = []
    for idx in range(best_start, min(best_end, best_start + 5)):
        snippet = lines[idx]
        if len(snippet) > 120:
            snippet = snippet[:120] + "..."
        preview_lines.append(f"  {idx + 1}: {snippet}")
    offset_hint = max(1, line_start - 5)
    return (
        f"最接近的内容位于约第 {line_start}-{line_end} 行（相似度 {best_ratio:.0%}）：\n"
        + "\n".join(preview_lines)
        + f"\n请先调用 read_file(file_path=\"{path}\", offset={offset_hint}, limit=60) 核对准确内容后重试。"
    )


def _locate_edit_line_span(
    content: str,
    old_content: str,
    replace_all: bool,
) -> Optional[tuple[int, int]]:
    if not old_content:
        return None
    content = _normalize_newlines(content)
    old_content = _normalize_newlines(old_content)
    if old_content in content:
        idx = content.find(old_content)
        start_line = content.count("\n", 0, idx) + 1
        end_line = start_line + old_content.count("\n")
        return start_line, end_line
    lines = content.splitlines()
    old_lines = old_content.splitlines()
    norm_lines = [l.strip() for l in lines]
    norm_old_lines = [l.strip() for l in old_lines]
    if norm_old_lines:
        limit = len(norm_lines) - len(norm_old_lines)
        for i in range(max(0, limit + 1)):
            if all(norm_lines[i + j] == norm_old_lines[j] for j in range(len(norm_old_lines))):
                return i + 1, i + len(norm_old_lines)
    return None


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _apply_edit_spec(
    content: str,
    old_content: str,
    new_content: str,
    replace_all: bool,
    path: Path,
    label: str = "",
) -> tuple[Optional[str], Optional[str]]:
    """在内存中应用单段替换（精确匹配优先，失败时回退忽略首尾空白匹配）。"""
    tag = f"{label}: " if label else ""
    # read_file 返回统一的 LF。匹配时兼容三种行尾，但只改动匹配范围。
    old_content = _normalize_newlines(old_content)
    new_content = _normalize_newlines(new_content)
    pattern = None
    if "\r" in content and "\n" in old_content:
        line_break = r"(?:\r\n|\r(?!\n)|(?<!\r)\n)"
        pattern = re.compile(line_break.join(re.escape(part) for part in old_content.split("\n")))
        match_count = sum(1 for _ in pattern.finditer(content))
    else:
        match_count = content.count(old_content)
    if match_count > 1 and not replace_all:
        return None, (
            f"{tag}old_content 在 {path} 中匹配到 {match_count} 处，存在歧义未修改。"
            "请提供更多前后文使其唯一匹配，或设置 replace_all=true 全部替换。"
        )
    first_break = re.search(r"\r\n?|\n", content)
    newline = first_break.group() if first_break else "\n"
    if match_count:
        if pattern is None:
            return content.replace(old_content, new_content.replace("\n", newline)), None

        def replace_block(match: re.Match[str]) -> str:
            sep = re.search(r"\r\n?|\n", match.group())
            return new_content.replace("\n", sep.group() if sep else newline)

        return pattern.sub(replace_block, content), None

    lines = content.splitlines(keepends=True)
    old_lines = old_content.splitlines()
    norm_lines = [l.strip() for l in lines]
    norm_old_lines = [l.strip() for l in old_lines]

    matches: list[int] = []
    if norm_old_lines:
        i = 0
        limit = len(norm_lines) - len(norm_old_lines)
        while i <= limit:
            if all(norm_lines[i + j] == norm_old_lines[j] for j in range(len(norm_old_lines))):
                matches.append(i)
                i += len(norm_old_lines)
            else:
                i += 1

    if len(matches) > 1 and not replace_all:
        return None, (
            f"{tag}old_content 在 {path} 中匹配到 {len(matches)} 处，存在歧义未修改。"
            "请提供更多前后文使其唯一匹配，或设置 replace_all=true 全部替换。"
        )
    if matches:
        replacement_lines = new_content.splitlines()
        for found_idx in reversed(matches):
            end = found_idx + len(old_lines)
            last = lines[end - 1]
            tail = last[len(last.rstrip("\r\n")):]
            replacement = (tail or newline).join(replacement_lines) + tail
            lines[found_idx:end] = [replacement] if replacement_lines else []
        return "".join(lines), None

    hint = _find_near_match_hint(content, old_content, path)
    return None, (
        f"{tag}Could not find the content to replace in {path}. "
        "Tried exact match and line-based whitespace-insensitive match.\n"
        f"{hint}"
    )


class EditFileTool(FileWriteTool):
    name = "edit_file"
    description = (
        "Edit an existing file by exact replacement (read the file first via read_file). "
        "Batch multiple edits in the same file atomically via `edits`. "
        "All edits are validated in memory before writing."
    )

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path to the file to edit (relative to working directory or absolute).",
                    },
                    "old_content": {
                        "type": "string",
                        "description": "The exact content to find and replace (single-edit mode).",
                    },
                    "new_content": {
                        "type": "string",
                        "description": "The new content to replace with (single-edit mode).",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "If true, replace all occurrences. Default is false (requires a unique match).",
                    },
                    "edits": {
                        "type": "array",
                        "description": "Optional list of edits applied atomically in order to the same file.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "old_content": {"type": "string"},
                                "new_content": {"type": "string"},
                                "replace_all": {"type": "boolean"},
                            },
                            "required": ["old_content", "new_content"],
                        },
                    },
                },
                "required": ["file_path"],
            },
        )

    def _execute_sync(
        self, arguments: dict[str, Any], working_dir: str, *, guard: Optional[FileWriteGuard] = None
    ) -> ToolResult:
        file_path = arguments.get("file_path")
        if file_path is None or file_path == "":
            file_path = arguments.get("path")
        if not isinstance(file_path, str) or not file_path.strip():
            return ToolResult(
                success=False,
                output="",
                error="file_path must be a non-empty string.",
            )

        edit_ops: list[tuple[str, str, bool]] = []
        is_batch = "edits" in arguments
        if is_batch:
            raw_edits = arguments["edits"]
            if not isinstance(raw_edits, list) or not raw_edits:
                return ToolResult(
                    success=False,
                    output="",
                    error="edits must be a non-empty list of edit objects.",
                )
            for idx, entry in enumerate(raw_edits):
                if not isinstance(entry, dict):
                    return ToolResult(
                        success=False,
                        output="",
                        error=f"edits[{idx}] must be an object.",
                    )
                parsed = _parse_edit_spec(entry, prefix=f"edits[{idx}].")
                if isinstance(parsed, str):
                    return ToolResult(success=False, output="", error=parsed)
                edit_ops.append(parsed)
        else:
            parsed = _parse_edit_spec(arguments)
            if isinstance(parsed, str):
                return ToolResult(success=False, output="", error=parsed)
            edit_ops.append(parsed)

        resolved = _resolve_safe_path(file_path, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        if not path.exists():
            return ToolResult(success=False, output="", error=f"File not found: {path}")

        try:
            encoding, err_mode = detect_text_encoding(path)
            content: Optional[str] = None
            bom = ""
            if err_mode == "strict":
                attempts = [encoding]
                if encoding == "utf-8":
                    attempts.append("gb18030")
                raw = path.read_bytes()
                for try_enc in attempts:
                    try:
                        content = raw.decode(try_enc)
                        encoding = try_enc
                        break
                    except UnicodeDecodeError:
                        continue
                if encoding in ("utf-16", "utf-32"):
                    # 通用 utf-16/32 编码器会写入本机字节序，需显式保留原文件的 BOM。
                    big_endian = raw.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF32_BE))
                    encoding += "-be" if big_endian else "-le"
                    bom = "\ufeff"
                del raw
            if content is None:
                return ToolResult(
                    success=False,
                    output="",
                    error=f"无法无损识别文件编码，已拒绝修改以避免损坏内容：{path}",
                )

            working_content = content
            spans: list[str] = []
            for idx, (old_c, new_c, rep_all) in enumerate(edit_ops):
                label = f"edits[{idx}]" if is_batch else ""
                span = _locate_edit_line_span(working_content, old_c, rep_all)
                updated, err = _apply_edit_spec(working_content, old_c, new_c, rep_all, path, label=label)
                if err is not None or updated is None:
                    return ToolResult(success=False, output="", error=err or "Edit failed.")
                if span is not None:
                    s_line, e_line = span
                    spans.append(f"第 {s_line} 行" if s_line == e_line else f"第 {s_line}-{e_line} 行")
                working_content = updated

            changed = _atomic_write_text(path, bom + working_content, encoding=encoding, guard=guard)
            if not changed:
                return ToolResult(True, f"File unchanged: {path}", metadata={"changed": False})
            span_note = f"（约 {', '.join(spans[:4])}{' 等' if len(spans) > 4 else ''}）" if spans else ""

            if is_batch:
                return ToolResult(
                    success=True,
                    output=f"Successfully applied {len(edit_ops)} edits to file: {path}{span_note}",
                )
            return ToolResult(
                success=True,
                output=f"Successfully edited file: {path}{span_note}",
            )
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot edit {path}",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))


class ListDirectoryTool(Tool):
    name = "list_directory"
    description = "List files and directories in a given path. Use '.' for current directory."

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The absolute path to the directory to list. Use '.' for current directory.",
                    },
                },
                "required": ["path"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        return await asyncio.to_thread(self._execute_sync, arguments, working_dir)

    def _execute_sync(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        dir_path = arguments.get("path") or "."

        resolved = _resolve_safe_path(dir_path, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        if not path.exists():
            return ToolResult(success=False, output="", error=f"Directory not found: {path}")

        if not path.is_dir():
            return ToolResult(success=False, output="", error=f"Not a directory: {path}")

        try:
            output_lines = []
            for item in sorted(path.iterdir()):
                prefix = "[DIR]  " if item.is_dir() else "       "
                output_lines.append(f"{prefix}{item.name}")

            return ToolResult(success=True, output="\n".join(output_lines))
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot access {path}\nYou don't have permission to read this directory.",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))


class SearchFilesTool(Tool):
    name = "search_files"
    description = (
        "Search for files matching a glob pattern in a directory (respects .gitignore). "
        "Prefer this over shell find/dir/ls commands."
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
                        "description": "Glob pattern to match files (e.g., '*.py', '**/*.js').",
                    },
                    "path": {
                        "type": "string",
                        "description": "The directory to search in. Use '.' for current directory.",
                    },
                },
                "required": ["pattern"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        return await asyncio.to_thread(self._execute_sync, arguments, working_dir)

    def _execute_sync(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        pattern = arguments.get("pattern", "*")
        search_path = arguments.get("path") or "."

        resolved = _resolve_safe_path(search_path, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        if not path.exists():
            return ToolResult(success=False, output="", error=f"Directory not found: {path}")

        try:
            base = Path(working_dir).resolve()
            matcher = GitIgnoreMatcher(base)
            regex = _glob_pattern_to_regex(pattern)
            all_matches: list[str] = []
            total = 0
            capped = False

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

                for name in files:
                    file_path = root_path / name
                    if (is_reparse_or_symlink(file_path) and not is_within_working_dir(file_path, base)) or not is_within_working_dir(file_path, base):
                        continue
                    rel_base = file_path.relative_to(base).as_posix()
                    if matcher.is_ignored(rel_base, is_dir=False):
                        continue
                    rel_search = file_path.relative_to(path).as_posix()
                    if _match_glob(rel_search, regex):
                        total += 1
                        if len(all_matches) < MAX_COLLECTED_FILE_MATCHES:
                            all_matches.append(str(file_path.relative_to(path)))
                        if total >= MAX_COUNTED_FILE_MATCHES:
                            capped = True
                            break
                if capped:
                    break

            all_matches.sort()
            matches = all_matches[:100]
            output = "\n".join(matches)
            if total > 100:
                suffix = "+" if capped else ""
                output += f"\n\n[... 共 {total}{suffix} 个文件，仅显示前 100 个]"

            return ToolResult(success=True, output=output)
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot search in {path}",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))


class DeleteFileTool(Tool):
    name = "delete_file"
    description = "Delete a file or directory within the workspace (recoverable via /undo quarantine trash). Use with caution."

    def __init__(self, checkpoints: Any = None):
        self.checkpoints = checkpoints

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "The absolute path to the file or directory to delete.",
                    },
                },
                "required": ["file_path"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        return await asyncio.to_thread(self._execute_sync, arguments, working_dir)

    def _execute_sync(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        file_path = arguments.get("file_path", "")
        if not file_path:
            return ToolResult(success=False, output="", error="No file path provided")

        resolved = _resolve_safe_link_path(file_path, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        if path == Path(working_dir).resolve():
            return ToolResult(success=False, output="", error="Cannot delete the working directory itself")

        if not path.exists() and not is_reparse_or_symlink(path):
            return ToolResult(success=False, output="", error=f"Path not found: {path}")

        try:
            if self.checkpoints is not None and hasattr(self.checkpoints, "quarantine_path"):
                trashed = self.checkpoints.quarantine_path(path)
                if trashed is None:
                    return ToolResult(
                        False, "", f"无法将 {path} 移入隔离回收区，已中止删除。"
                    )
                return ToolResult(
                    success=True,
                    output=f"Successfully deleted (moved to recoverable trash): {path}",
                    metadata={"trashed_to": str(trashed)},
                )
            if is_reparse_or_symlink(path) or path.is_file():
                remove_reparse_or_file(path)
            elif path.is_dir():
                import shutil
                shutil.rmtree(path)

            return ToolResult(success=True, output=f"Successfully deleted: {path}")
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot delete {path}",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))


class CreateDirectoryTool(Tool):
    name = "create_directory"
    description = "Create a new directory. Creates parent directories if needed."

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "directory_path": {
                        "type": "string",
                        "description": "The absolute path of the directory to create.",
                    },
                },
                "required": ["directory_path"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        return await asyncio.to_thread(self._execute_sync, arguments, working_dir)

    def _execute_sync(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        dir_path = arguments.get("directory_path") or ""
        if not dir_path:
            return ToolResult(success=False, output="", error="No directory path provided")

        resolved = _resolve_safe_path(dir_path, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        try:
            try:
                path.mkdir(parents=True)
            except FileExistsError:
                if not path.is_dir():
                    raise
                return ToolResult(True, f"Directory already exists: {path}", metadata={"changed": False})
            return ToolResult(True, f"Successfully created directory: {path}", metadata={"changed": True})
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot create directory {path}",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))


class MoveFileTool(Tool):
    name = "move_file"
    description = "Move or rename a file or directory."

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "The source file or directory path.",
                    },
                    "destination": {
                        "type": "string",
                        "description": "The destination file or directory path.",
                    },
                },
                "required": ["source", "destination"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        return await asyncio.to_thread(self._execute_sync, arguments, working_dir)

    def _execute_sync(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        source = arguments.get("source") or ""
        destination = arguments.get("destination") or ""
        if not source or not destination:
            return ToolResult(success=False, output="", error="Both source and destination are required")

        src_resolved = _resolve_safe_link_path(source, working_dir)
        if isinstance(src_resolved, str):
            return ToolResult(success=False, output="", error=src_resolved)
        src_path = src_resolved

        dst_resolved = _resolve_safe_link_path(destination, working_dir)
        if isinstance(dst_resolved, str):
            return ToolResult(success=False, output="", error=dst_resolved)
        dst_path = dst_resolved
        base = Path(working_dir).resolve()
        if is_reparse_or_symlink(dst_path) and not is_within_working_dir(dst_path, base):
            return ToolResult(
                success=False,
                output="",
                error=f"Path traversal denied: {destination} is outside working directory",
            )

        if src_path == base:
            return ToolResult(success=False, output="", error="Cannot move the working directory itself")

        if not src_path.exists() and not is_reparse_or_symlink(src_path):
            return ToolResult(success=False, output="", error=f"Source not found: {src_path}")

        try:
            import shutil
            actual_dst = (
                dst_path / src_path.name
                if dst_path.exists() and dst_path.is_dir() and not is_reparse_or_symlink(dst_path) and dst_path != src_path
                else dst_path
            )
            if actual_dst != dst_path:
                dst_child_err = validate_path_ancestors_under_root(
                    actual_dst, base, allow_leaf_symlink=False
                )
                if dst_child_err:
                    return ToolResult(success=False, output="", error=dst_child_err)
            dst_existed = actual_dst.exists()
            actual_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_path), str(actual_dst))
            return ToolResult(
                success=True,
                output=f"Successfully moved {src_path} to {dst_path}",
                metadata={"created": not dst_existed, "target_path": str(actual_dst)},
            )
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot move {src_path}",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))


class CopyFileTool(Tool):
    name = "copy_file"
    description = "Copy a file or directory."

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "The source file or directory path.",
                    },
                    "destination": {
                        "type": "string",
                        "description": "The destination file or directory path.",
                    },
                },
                "required": ["source", "destination"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        return await asyncio.to_thread(self._execute_sync, arguments, working_dir)

    def _execute_sync(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        source = arguments.get("source") or ""
        destination = arguments.get("destination") or ""
        if not source or not destination:
            return ToolResult(success=False, output="", error="Both source and destination are required")

        resolved = resolve_copy_target(source, destination, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        src_path, actual_dst, is_file_copy = resolved

        if not src_path.exists():
            return ToolResult(success=False, output="", error=f"Source not found: {src_path}")

        base = Path(working_dir).resolve()
        try:
            import shutil
            if is_file_copy:
                if actual_dst.exists() and actual_dst.is_dir():
                    return ToolResult(
                        success=False,
                        output="",
                        error=f"Destination is a directory: {actual_dst}",
                    )
                if os.path.normcase(str(src_path)) == os.path.normcase(str(actual_dst)):
                    return ToolResult(
                        success=False,
                        output="",
                        error="Source and destination are the same file",
                    )
                dst_existed = actual_dst.exists()
                actual_dst.parent.mkdir(parents=True, exist_ok=True)
                pre_err = validate_path_ancestors_under_root(
                    actual_dst, base, allow_leaf_symlink=False
                )
                if pre_err:
                    return ToolResult(success=False, output="", error=pre_err)
                # 通过同目录临时文件原子替换，防止跟随目标位置已有符号链接或目录联接写入工作区外
                tmp_path = actual_dst.parent / f".{actual_dst.name}.{uuid.uuid4().hex[:8]}.tmp"
                try:
                    shutil.copy2(str(src_path), str(tmp_path))
                    post_err = validate_path_ancestors_under_root(
                        actual_dst, base, allow_leaf_symlink=False
                    )
                    if post_err:
                        return ToolResult(success=False, output="", error=post_err)
                    os.replace(tmp_path, actual_dst)
                except Exception:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                dst_label = actual_dst
            else:
                dst_path = actual_dst
                if dst_path == src_path or src_path in dst_path.parents:
                    return ToolResult(
                        success=False,
                        output="",
                        error="Cannot copy a directory into itself",
                    )

                # copytree 默认解引用符号链接与目录联接，必须递归校验可达目录并防范目录环
                def _validate_copy_tree(cur_dir: Path, ancestors: set[Path]) -> Optional[str]:
                    for item in cur_dir.iterdir():
                        if is_reparse_or_symlink(item):
                            if not is_within_working_dir(item, base):
                                return "Path traversal denied: source directory contains symlink outside working directory (reparse point)"
                            resolved_item = item.resolve()
                            if resolved_item.is_dir():
                                if resolved_item in ancestors:
                                    return "Cannot copy directory: cyclic symlink detected"
                                nested_err = _validate_copy_tree(resolved_item, ancestors | {resolved_item})
                                if nested_err:
                                    return nested_err
                        elif item.is_dir():
                            if not is_within_working_dir(item, base):
                                return "Path traversal denied: source directory contains path outside working directory"
                            resolved_item = item.resolve()
                            if resolved_item in ancestors:
                                return "Cannot copy directory: cyclic symlink detected"
                            nested_err = _validate_copy_tree(item, ancestors | {resolved_item})
                            if nested_err:
                                return nested_err
                    return None

                tree_err = _validate_copy_tree(src_path, {src_path.resolve()})
                if tree_err:
                    return ToolResult(success=False, output="", error=tree_err)
                dst_existed = actual_dst.exists()
                shutil.copytree(str(src_path), str(dst_path))
                dst_label = dst_path
            
            return ToolResult(
                success=True,
                output=f"Successfully copied {src_path} to {dst_label}",
                metadata={"created": not dst_existed, "target_path": str(actual_dst)},
            )
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot copy {src_path}",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))


class GetFileInfoTool(Tool):
    name = "get_file_info"
    description = "Get detailed information about a file or directory (size, modification time, etc.)."

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "The absolute path to the file or directory.",
                    },
                },
                "required": ["file_path"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        return await asyncio.to_thread(self._execute_sync, arguments, working_dir)

    def _execute_sync(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        import datetime

        file_path = arguments.get("file_path", "")
        if not file_path:
            return ToolResult(success=False, output="", error="No file path provided")

        resolved = _resolve_safe_path(file_path, working_dir)
        if isinstance(resolved, str):
            return ToolResult(success=False, output="", error=resolved)
        path = resolved

        if not path.exists():
            return ToolResult(success=False, output="", error=f"Path not found: {path}")

        try:
            stat = path.stat()
            
            info = [
                f"Path: {path}",
                f"Type: {'Directory' if path.is_dir() else 'File'}",
                f"Size: {stat.st_size:,} bytes",
                f"Created: {datetime.datetime.fromtimestamp(stat.st_ctime).isoformat()}",
                f"Modified: {datetime.datetime.fromtimestamp(stat.st_mtime).isoformat()}",
                f"Accessed: {datetime.datetime.fromtimestamp(stat.st_atime).isoformat()}",
            ]
            
            if path.is_file():
                info.append(f"Extension: {path.suffix}")
                info.append(f"Permissions: {oct(stat.st_mode)[-3:]}")
            
            return ToolResult(success=True, output="\n".join(info))
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot access {path}",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))
