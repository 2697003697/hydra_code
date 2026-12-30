"""
工作区忽略规则与二进制文件检测工具。
统一服务于代码库上下文扫描、文件搜索与代码检索。
"""

import codecs
import fnmatch
import re
import subprocess
from pathlib import Path
from typing import Optional

from .encoding import bom_encoding

DEFAULT_IGNORE_DIRS = frozenset({
    ".git", ".svn", ".hg", "__pycache__", "node_modules",
    ".venv", "venv", "env", ".env", "build", "dist",
    "target", "out", "bin", "obj", ".idea", ".vscode",
    ".tox", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".cache", "egg-info",
})


def _translate_glob_char_class(pattern: str, start: int) -> tuple[str, int]:
    """安全转换 glob 字符类 `[...]`，非法语法或反向区间退回字面转义避免抛 re.error。"""
    length = len(pattern)
    j = start + 1
    if j >= length:
        return re.escape("["), start + 1
    negate = pattern[j] in ("!", "^")
    if negate:
        j += 1
    if j < length and pattern[j] == "]":
        j += 1
    end = pattern.find("]", j)
    if end == -1:
        return re.escape("["), start + 1
    inner = pattern[start + 1 : end]
    if negate:
        inner = "^" + inner[1:]
    # 转义反斜杠与左方括号，防止 Python 3.13 嵌套字符集警告或正则编译异常
    escaped_inner = inner.replace("\\", "\\\\").replace("[", "\\[")
    expr = f"[{escaped_inner}]"
    try:
        re.compile(expr)
    except re.error:
        return re.escape("["), start + 1
    return expr, end + 1


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """将简化 gitignore 通配符（支持 *、?、**）编译为正则。"""
    regex_parts: list[str] = []
    i = 0
    length = len(pattern)
    while i < length:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < length and pattern[i + 1] == "*":
                if i + 2 < length and pattern[i + 2] == "/":
                    regex_parts.append("(?:.*/)?")
                    i += 3
                else:
                    regex_parts.append(".*")
                    i += 2
            else:
                regex_parts.append("[^/]*")
                i += 1
        elif ch == "?":
            regex_parts.append("[^/]")
            i += 1
        elif ch == "[":
            piece, i = _translate_glob_char_class(pattern, i)
            regex_parts.append(piece)
        else:
            regex_parts.append(re.escape(ch))
            i += 1
    try:
        return re.compile("^" + "".join(regex_parts) + "$")
    except re.error:
        return re.compile("^" + re.escape(pattern) + "$")


class _GitIgnoreRule:
    """单条 .gitignore 规则。"""

    def __init__(self, negated: bool, dir_only: bool, anchored: bool, pattern: str):
        self.negated = negated
        self.dir_only = dir_only
        self.anchored = anchored
        self.pattern = pattern
        self._regex = _glob_to_regex(pattern)
        self._has_wildcards = any(c in pattern for c in "*?[")

    def matches(self, rel_posix: str, is_dir: bool) -> bool:
        # is_ignored 已按规则顺序检查过每层父目录。此处仅匹配当前目录项，
        # 否则先忽略再放行的父目录会被正向规则再次命中。
        if self.dir_only and not is_dir:
            return False
        if self.anchored:
            return self._match_target(rel_posix)
        return self._match_name(rel_posix.rsplit("/", 1)[-1])

    def _match_target(self, target: str) -> bool:
        return bool(self._regex.match(target))

    def _match_name(self, name: str) -> bool:
        if self._has_wildcards:
            return fnmatch.fnmatchcase(name, self.pattern)
        return name == self.pattern


def _strip_trailing_unescaped_spaces(line: str) -> str:
    """移除行尾未转义的空白字符，保留 `\\ ` 形式的显式空格。"""
    end = len(line)
    while end > 0 and line[end - 1] in (" ", "\t"):
        bs_count = 0
        j = end - 2
        while j >= 0 and line[j] == "\\":
            bs_count += 1
            j -= 1
        if bs_count % 2 == 1:
            break
        end -= 1
    return line[:end]


def _unescape_gitignore_spaces(pattern: str) -> str:
    """还原转义空格 `\\ `，保留连续反斜杠语义。"""
    parts: list[str] = []
    i = 0
    length = len(pattern)
    while i < length:
        if pattern[i] == "\\" and i + 1 < length and pattern[i + 1] == " ":
            parts.append(" ")
            i += 2
        elif pattern[i] == "\\" and i + 1 < length and pattern[i + 1] == "\\":
            parts.append(pattern[i:i + 2])
            i += 2
        else:
            parts.append(pattern[i])
            i += 1
    return "".join(parts)


def _parse_gitignore_line(raw_line: str) -> Optional[_GitIgnoreRule]:
    line = raw_line.rstrip("\r\n")
    if not line or line.lstrip().startswith("#"):
        return None
    stripped = _strip_trailing_unescaped_spaces(line)
    if not stripped:
        return None

    negated = False
    if stripped.startswith("!"):
        negated = True
        stripped = stripped[1:]
        if not stripped:
            return None
    elif stripped.startswith(r"\#") or stripped.startswith(r"\!"):
        stripped = stripped[1:]

    stripped = _unescape_gitignore_spaces(stripped)

    dir_only = stripped.endswith("/")
    if dir_only:
        stripped = stripped.rstrip("/")
        if not stripped:
            return None

    anchored = stripped.startswith("/") or "/" in stripped
    if stripped.startswith("/"):
        stripped = stripped.lstrip("/")
    if not stripped:
        return None

    return _GitIgnoreRule(negated, dir_only, anchored, stripped)


def _load_rules_file(file_path: Path) -> list[_GitIgnoreRule]:
    if not file_path.is_file():
        return []
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rules: list[_GitIgnoreRule] = []
    for raw_line in content.splitlines():
        rule = _parse_gitignore_line(raw_line)
        if rule is not None:
            rules.append(rule)
    return rules


def _has_default_ignored_part(rel_posix: str) -> bool:
    for part in rel_posix.split("/"):
        if part in DEFAULT_IGNORE_DIRS or part.endswith(".egg-info"):
            return True
    return False


class GitIgnoreMatcher:
    """支持默认忽略目录、`.git/info/exclude` 与嵌套 `.gitignore` 的路径匹配器。"""

    def __init__(self, root_path: Path):
        self.root_path = root_path.resolve()
        self._rules_by_dir: dict[str, list[_GitIgnoreRule]] = {}
        self._get_scope_rules("")

    def _get_scope_rules(self, scope: str) -> list[_GitIgnoreRule]:
        cached = self._rules_by_dir.get(scope)
        if cached is not None:
            return cached
        rules: list[_GitIgnoreRule] = []
        if not scope:
            exclude_path = self.root_path / ".git" / "info" / "exclude"
            rules.extend(_load_rules_file(exclude_path))
            rules.extend(_load_rules_file(self.root_path / ".gitignore"))
        else:
            rules.extend(_load_rules_file(self.root_path / scope / ".gitignore"))
        self._rules_by_dir[scope] = rules
        return rules

    def _eval_rules(self, target_posix: str, is_dir: bool) -> bool:
        parts = target_posix.split("/")
        scopes = [""]
        for idx in range(len(parts) - 1):
            scopes.append("/".join(parts[:idx + 1]))

        ignored = False
        for scope in scopes:
            rules = self._get_scope_rules(scope)
            if not rules:
                continue
            rel_in_scope = target_posix[len(scope) + 1:] if scope else target_posix
            for rule in rules:
                if rule.matches(rel_in_scope, is_dir=is_dir):
                    ignored = not rule.negated
        return ignored

    def is_ignored(self, rel_posix_path: str, is_dir: bool = False) -> bool:
        """判断相对工作区的 POSIX 路径是否应被忽略。"""
        normalized = rel_posix_path.replace("\\", "/").strip("/")
        if not normalized or normalized == ".":
            return False
        if _has_default_ignored_part(normalized):
            return True

        parts = normalized.split("/")
        # 按 Git 语义，任一父目录被忽略后，其子路径不可再被否定规则救回
        for idx in range(len(parts) - 1):
            ancestor = "/".join(parts[:idx + 1])
            if self._eval_rules(ancestor, is_dir=True):
                return True
        return self._eval_rules(normalized, is_dir=is_dir)


def list_git_workspace_files(root_path: Path, *, timeout: float = 2.5) -> Optional[list[str]]:
    """在 Git 仓库中通过 `git ls-files -z` 获取受忽略规则约束的文件列表；不可用时返回 None。"""
    from ..security import resolve_trusted_executable

    resolved = root_path.resolve()
    if not any((p / ".git").exists() for p in (resolved, *resolved.parents)):
        return None
    git_bin = resolve_trusted_executable("git", working_dir=str(resolved), win_exts=(".exe", ".com"))
    if git_bin is None:
        return None
    try:
        proc = subprocess.run(
            [
                str(git_bin),
                "-C",
                str(resolved),
                "-c",
                "core.quotepath=false",
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "-z",
            ],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None

    files: list[str] = []
    for raw in proc.stdout.split(b"\x00"):
        if not raw:
            continue
        rel_posix = raw.decode("utf-8", errors="replace").replace("\\", "/").lstrip("/")
        if not rel_posix or _has_default_ignored_part(rel_posix):
            continue
        files.append(rel_posix)
    return files


def is_binary_file(path: Path, sample_size: int = 8192) -> bool:
    """UTF-16/32 中的零字节可能是文本编码的一部分，按 BOM 解码后再检查。"""
    try:
        with open(path, "rb") as f:
            chunk = f.read(sample_size)
        encoding = bom_encoding(chunk)
        if encoding in ("utf-16", "utf-32"):
            decoder = codecs.getincrementaldecoder(encoding)()
            return "\x00" in decoder.decode(chunk, final=len(chunk) < sample_size)
        return b"\x00" in chunk
    except UnicodeError:
        return True
    except OSError:
        return False
