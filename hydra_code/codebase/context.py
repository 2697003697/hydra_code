"""
为大型代码库提供智能的上下文管理。
实现延迟加载与智能上下文构建。
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class FileInfo:
    path: str
    language: str
    size: int
    lines: int
    content: str = ""
    loaded: bool = False


@dataclass
class WorkHistory:
    files_created: list[str] = field(default_factory=list)
    files_modified: list[str] = field(default_factory=list)
    commands_run: list[str] = field(default_factory=list)
    
    def add_file_created(self, path: str):
        if path not in self.files_created:
            self.files_created.append(path)
    
    def add_file_modified(self, path: str):
        if path not in self.files_modified:
            self.files_modified.append(path)
    
    def add_command(self, cmd: str):
        self.commands_run.append(cmd)
    
    def get_summary(self) -> str:
        lines = []
        
        if self.files_created:
            lines.append(f"\n## 创建的文件: {', '.join(self.files_created)}")
        
        if self.files_modified:
            lines.append(f"\n## 修改的文件: {', '.join(self.files_modified)}")
        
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

IGNORE_DIRS = {
    ".git", ".svn", ".hg", "__pycache__", "node_modules",
    "venv", ".venv", "env", ".env", "build", "dist",
    "target", "out", "bin", "obj", ".idea", ".vscode",
    ".tox", ".pytest_cache", ".mypy_cache", "egg-info",
}

PRIORITY_EXTENSIONS = {
    ".py": 1, ".js": 2, ".ts": 2, ".tsx": 2, ".jsx": 2,
    ".json": 3, ".yaml": 3, ".yml": 3, ".md": 4, ".html": 5, ".css": 5,
}

MAX_FILE_SIZE = 30000
MAX_CONTEXT_SIZE = 80000


class SmartContext:
    def __init__(self, root_path: Path, work_history: Optional[WorkHistory] = None):
        self.root_path = root_path.resolve()
        self.work_history = work_history
        self.files: list[FileInfo] = []
        self.file_index: dict[str, FileInfo] = {}
        self._scanned = False
    
    def scan(self, max_files: int = 200):
        if self._scanned:
            return
        
        all_files = []
        
        for root, dirs, files in os.walk(self.root_path):
            dirs[:] = [d for d in dirs if d not in IGNORE_DIRS and not d.startswith(".")]
            
            for file in files:
                file_path = Path(root) / file
                ext = file_path.suffix.lower()
                language = LANGUAGE_EXTENSIONS.get(ext, "")
                
                if not language:
                    continue
                
                try:
                    rel_path = str(file_path.relative_to(self.root_path))
                    size = file_path.stat().st_size
                    lines = self._count_lines(file_path)
                    
                    info = FileInfo(
                        path=rel_path,
                        language=language,
                        size=size,
                        lines=lines,
                    )
                    all_files.append(info)
                except Exception:
                    continue
        
        all_files.sort(key=lambda x: (PRIORITY_EXTENSIONS.get(Path(x.path).suffix, 10), -x.size))
        
        self.files = all_files[:max_files]
        self.file_index = {f.path: f for f in self.files}
        self._scanned = True
    
    def _count_lines(self, file_path: Path) -> int:
        try:
            with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                return sum(1 for _ in f)
        except Exception:
            return 0
    
    def read_file(self, file_path: str) -> str:
        if file_path in self.file_index:
            info = self.file_index[file_path]
            if info.loaded:
                return info.content
            
            full_path = self.root_path / file_path
            try:
                with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read(MAX_FILE_SIZE + 1)
                    if len(content) > MAX_FILE_SIZE:
                        content = content[:MAX_FILE_SIZE] + "\n... (文件过大，已截断)"
                    info.content = content
                    info.loaded = True
                    return content
            except Exception as e:
                return f"# 无法读取: {e}"
        return ""
    
    def get_lightweight_context(self) -> str:
        lines = [
            f"# 工作区: {self.root_path.name}",
            f"路径: {self.root_path}",
            f"文件数: {len(self.files)}",
            "",
            "## 文件列表",
        ]
        
        for f in self.files[:30]:
            lines.append(f"- {f.path} ({f.language}, {f.lines}行, {f.size//1024}KB)")
        
        if len(self.files) > 30:
            lines.append(f"... 还有 {len(self.files) - 30} 个文件")
        
        if self.work_history:
            history = self.work_history.get_summary()
            if history:
                lines.append("")
                lines.append("## 工作历史")
                lines.append(history)
        
        return "\n".join(lines)
    
    def get_full_context(self, max_size: int = MAX_CONTEXT_SIZE) -> str:
        lines = [self.get_lightweight_context()]
        lines.append("")
        lines.append("## 文件内容")
        
        current_size = len("\n".join(lines))
        
        priority_files = []
        
        if self.work_history:
            for f in self.work_history.files_created[-5:]:
                if f in self.file_index:
                    priority_files.append(f)
            for f in self.work_history.files_modified[-5:]:
                if f in self.file_index and f not in priority_files:
                    priority_files.append(f)
        
        for f in self.files[:10]:
            if f.path not in priority_files:
                priority_files.append(f.path)
        
        loaded_count = 0
        for path in priority_files:
            if current_size > max_size:
                break
            
            content = self.read_file(path)
            if not content:
                continue
            
            file_section = f"\n### {path}\n```{self.file_index[path].language.lower()}\n{content}\n```\n"
            
            if current_size + len(file_section) > max_size:
                break
            
            lines.append(file_section)
            current_size += len(file_section)
            loaded_count += 1
        
        if loaded_count < len(priority_files):
            remaining = len(priority_files) - loaded_count
            lines.append(f"\n... 还有 {remaining} 个文件未加载")
        
        return "\n".join(lines)


def get_smart_context(root_path: Path, work_history: Optional[WorkHistory] = None) -> SmartContext:
    ctx = SmartContext(root_path, work_history)
    ctx.scan()
    return ctx
