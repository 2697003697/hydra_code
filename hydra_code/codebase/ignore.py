"""
工作区忽略规则与二进制文件检测工具。
统一服务于代码库上下文扫描、文件搜索与代码检索。
"""

import fnmatch
import re
from pathlib import Path

DEFAULT_IGNORE_DIRS = frozenset({
    ".git", ".svn", ".hg", "__pycache__", "node_modules",
    ".venv", "venv", "env", ".env", "build", "dist",
    "target", "out", "bin", "obj", ".idea", ".vscode",
    ".tox", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".cache", "egg-info",
})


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
            end = pattern.find("]", i + 1)
            if end == -1:
                regex_parts.append(re.escape(ch))
                i += 1
            else:
                group = pattern[i:end + 1].replace("\\", "\\\\")
                regex_parts.append(group)
                i = end + 1
        else:
            regex_parts.append(re.escape(ch))
            i += 1
    return re.compile("^" + "".join(regex_parts) + "$")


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
        if self.dir_only and not is_dir:
            # 目录规则也会屏蔽该目录下的所有子路径
            parts = rel_posix.split("/")[:-1]
            if not parts:
                return False
            if self.anchored:
                return any(
                    self._match_target("/".join(parts[:idx + 1]))
                    for idx in range(len(parts))
                )
            return any(self._match_name(p) for p in parts)

        if self.anchored:
            return self._match_target(rel_posix)

        name = rel_posix.rsplit("/", 1)[-1]
        if self._match_name(name):
            return True
        if is_dir:
            return False
        # 非锚定规则也检查是否匹配任意父目录名称（等价于忽略该目录）
        parent_parts = rel_posix.split("/")[:-1]
        return any(self._match_name(p) for p in parent_parts)

    def _match_target(self, target: str) -> bool:
        return bool(self._regex.match(target))

    def _match_name(self, name: str) -> bool:
        if self._has_wildcards:
            return fnmatch.fnmatchcase(name, self.pattern)
        return name == self.pattern


class GitIgnoreMatcher:
    """基于默认忽略目录与根目录 .gitignore 的路径匹配器。"""

    def __init__(self, root_path: Path):
        self.root_path = root_path.resolve()
        self._rules: list[_GitIgnoreRule] = []
        self._load_gitignore()

    def _load_gitignore(self) -> None:
        gitignore_path = self.root_path / ".gitignore"
        if not gitignore_path.is_file():
            return
        try:
            content = gitignore_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return

        for raw_line in content.splitlines():
            line = raw_line.rstrip("\r\n")
            if not line or line.lstrip().startswith("#"):
                continue
            # 去掉未转义的尾部空格
            stripped = line.rstrip()
            if not stripped:
                continue

            negated = False
            if stripped.startswith("!"):
                negated = True
                stripped = stripped[1:]
                if not stripped:
                    continue
            elif stripped.startswith(r"\#") or stripped.startswith(r"\!"):
                stripped = stripped[1:]

            dir_only = stripped.endswith("/")
            if dir_only:
                stripped = stripped.rstrip("/")
                if not stripped:
                    continue

            anchored = stripped.startswith("/") or "/" in stripped
            if stripped.startswith("/"):
                stripped = stripped.lstrip("/")
            if not stripped:
                continue

            self._rules.append(_GitIgnoreRule(negated, dir_only, anchored, stripped))

    def is_ignored(self, rel_posix_path: str, is_dir: bool = False) -> bool:
        """判断相对工作区的 POSIX 路径是否应被忽略。"""
        normalized = rel_posix_path.replace("\\", "/").strip("/")
        if not normalized or normalized == ".":
            return False

        parts = normalized.split("/")
        for part in parts:
            if part in DEFAULT_IGNORE_DIRS or part.endswith(".egg-info"):
                return True

        ignored = False
        for rule in self._rules:
            if rule.matches(normalized, is_dir=is_dir):
                ignored = not rule.negated
        return ignored


def is_binary_file(path: Path, sample_size: int = 8192) -> bool:
    """通过读取文件头部字节是否含空字节（NUL）判断是否为二进制文件。"""
    try:
        with open(path, "rb") as f:
            chunk = f.read(sample_size)
        return b"\x00" in chunk
    except OSError:
        return False
