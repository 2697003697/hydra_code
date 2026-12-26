"""
为大型代码库提供轻量的工作区文件索引与摘要构建。
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .ignore import DEFAULT_IGNORE_DIRS, GitIgnoreMatcher, list_git_workspace_files
from .repo_map import build_repo_map

MAX_WALK_SCANNED_FILES = 5000


@dataclass
class FileInfo:
    path: str
    language: str
    size: int


@dataclass
class WorkHistory:
    files_created: list[str] = field(default_factory=list)
    files_modified: list[str] = field(default_factory=list)
    files_deleted: list[str] = field(default_factory=list)
    commands_run: list[str] = field(default_factory=list)

    def add_file_created(self, path: str):
        if path and path not in self.files_created:
            self.files_created.append(path)

    def add_file_modified(self, path: str):
        if path and path not in self.files_modified:
            self.files_modified.append(path)

    def add_file_deleted(self, path: str):
        if path and path not in self.files_deleted:
            self.files_deleted.append(path)

    def add_command(self, cmd: str):
        self.commands_run.append(cmd)

    def get_summary(self) -> str:
        lines = []

        if self.files_created:
            lines.append(f"\n## 创建的文件: {', '.join(self.files_created)}")

        if self.files_modified:
            lines.append(f"\n## 修改的文件: {', '.join(self.files_modified)}")

        if self.files_deleted:
            lines.append(f"\n## 删除的文件: {', '.join(self.files_deleted)}")

        return "\n".join(lines) if lines else ""


LANGUAGE_EXTENSIONS = {
    ".py": "Python",
    ".js": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript React",
    ".jsx": "JavaScript React",
    ".java": "Java",
    ".go": "Go",
    ".rs": "Rust",
    ".c": "C",
    ".cpp": "C++",
    ".h": "C Header",
    ".hpp": "C++ Header",
    ".cs": "C#",
    ".rb": "Ruby",
    ".php": "PHP",
    ".swift": "Swift",
    ".kt": "Kotlin",
    ".html": "HTML",
    ".css": "CSS",
    ".scss": "SCSS",
    ".json": "JSON",
    ".yaml": "YAML",
    ".yml": "YAML",
    ".xml": "XML",
    ".toml": "TOML",
    ".md": "Markdown",
    ".txt": "Text",
    ".sh": "Shell",
    ".sql": "SQL",
}

IGNORE_DIRS = set(DEFAULT_IGNORE_DIRS)

PRIORITY_EXTENSIONS = {
    ".py": 1, ".js": 2, ".ts": 2, ".tsx": 2, ".jsx": 2,
    ".json": 3, ".yaml": 3, ".yml": 3, ".md": 4, ".html": 5, ".css": 5,
}


class SmartContext:
    def __init__(self, root_path: Path, work_history: Optional[WorkHistory] = None):
        self.root_path = root_path.resolve()
        self.work_history = work_history
        self.files: list[FileInfo] = []
        self.file_index: dict[str, FileInfo] = {}
        self._scanned = False
        self._repo_map: Optional[str] = None

    def scan(self, max_files: int = 200):
        if self._scanned:
            return

        all_files: list[FileInfo] = []
        git_files = list_git_workspace_files(self.root_path)

        if git_files is not None:
            for rel_posix in git_files[:MAX_WALK_SCANNED_FILES]:
                file_path = self.root_path / rel_posix
                ext = file_path.suffix.lower()
                language = LANGUAGE_EXTENSIONS.get(ext, "")
                if not language:
                    continue
                try:
                    if file_path.is_symlink() and not file_path.resolve().is_relative_to(self.root_path):
                        continue
                    if not file_path.is_file():
                        continue
                    size = file_path.stat().st_size
                    rel_path = str(Path(rel_posix))
                    all_files.append(FileInfo(
                        path=rel_path,
                        language=language,
                        size=size,
                    ))
                except OSError:
                    continue
        else:
            matcher = GitIgnoreMatcher(self.root_path)
            inspected = 0
            stop_walk = False
            for root, dirs, files in os.walk(self.root_path):
                if stop_walk:
                    break
                root_path = Path(root)
                kept_dirs = []
                for d in dirs:
                    if d.startswith(".") or d in IGNORE_DIRS:
                        continue
                    dir_path = root_path / d
                    if dir_path.is_symlink():
                        try:
                            if not dir_path.resolve().is_relative_to(self.root_path):
                                continue
                        except OSError:
                            continue
                    rel_dir = dir_path.relative_to(self.root_path).as_posix()
                    if matcher.is_ignored(rel_dir, is_dir=True):
                        continue
                    kept_dirs.append(d)
                dirs[:] = kept_dirs

                for file in files:
                    inspected += 1
                    if inspected > MAX_WALK_SCANNED_FILES:
                        stop_walk = True
                        break
                    file_path = root_path / file
                    ext = file_path.suffix.lower()
                    language = LANGUAGE_EXTENSIONS.get(ext, "")
                    if not language:
                        continue
                    try:
                        if file_path.is_symlink() and not file_path.resolve().is_relative_to(self.root_path):
                            continue
                        rel_posix = file_path.relative_to(self.root_path).as_posix()
                        if matcher.is_ignored(rel_posix, is_dir=False):
                            continue
                        rel_path = str(file_path.relative_to(self.root_path))
                        size = file_path.stat().st_size
                        all_files.append(FileInfo(
                            path=rel_path,
                            language=language,
                            size=size,
                        ))
                    except OSError:
                        continue

        all_files.sort(key=lambda x: (PRIORITY_EXTENSIONS.get(Path(x.path).suffix, 10), -x.size))

        self.files = all_files[:max_files]
        self.file_index = {f.path: f for f in self.files}
        self._scanned = True

    def get_lightweight_context(self) -> str:
        lines = [
            f"# 工作区: {self.root_path.name}",
            f"路径: {self.root_path}",
            f"文件数: {len(self.files)}",
            "",
            "## 文件列表",
        ]

        for f in self.files[:30]:
            size_str = f"{f.size}B" if f.size < 1024 else f"{f.size // 1024}KB"
            lines.append(f"- {f.path} ({f.language}, {size_str})")

        if len(self.files) > 30:
            lines.append(f"... 还有 {len(self.files) - 30} 个文件")

        if self._repo_map is None:
            self._repo_map = build_repo_map(self.root_path, self.files)
        if self._repo_map:
            lines.append("")
            lines.append("## 代码符号索引")
            lines.append(self._repo_map)

        if self.work_history:
            history = self.work_history.get_summary()
            if history:
                lines.append("")
                lines.append("## 工作历史")
                lines.append(history)

        return "\n".join(lines)


def get_smart_context(root_path: Path, work_history: Optional[WorkHistory] = None) -> SmartContext:
    ctx = SmartContext(root_path, work_history)
    ctx.scan()
    return ctx
