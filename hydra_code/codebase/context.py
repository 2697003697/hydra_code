"""
为大型代码库提供轻量的工作区文件索引与摘要构建。
"""

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .ignore import DEFAULT_IGNORE_DIRS, GitIgnoreMatcher, list_git_workspace_files
from .repo_map import build_repo_map
from ..security import is_reparse_or_symlink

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


def _read_git_branch_name(root_path: Path) -> str:
    current = root_path.resolve()
    for candidate in (current, *current.parents[:6]):
        dot_git = candidate / ".git"
        if not dot_git.exists():
            continue
        git_dir = dot_git
        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                return ""
            if not content.lower().startswith("gitdir:"):
                return ""
            raw_target = content.split(":", 1)[1].strip()
            target = Path(raw_target)
            git_dir = target if target.is_absolute() else (candidate / target)
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return ""
        try:
            head = head_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return ""
        if head.startswith("ref: "):
            return head[5:].strip().removeprefix("refs/heads/")
        return head[:7] if head else ""
    return ""


def _venv_site_packages_dirs(venv_dir: Path) -> list[Path]:
    candidates = [venv_dir / "Lib" / "site-packages"]
    lib_dir = venv_dir / "lib"
    if lib_dir.is_dir():
        try:
            for child in lib_dir.iterdir():
                sp = child / "site-packages"
                if sp.is_dir():
                    candidates.append(sp)
        except OSError:
            pass
    return [p for p in candidates if p.is_dir()]


def detect_workspace_toolchain(root_path: Path) -> list[str]:
    """零子进程读取根目录元数据文件，生成紧凑的开发环境与验证命令提示。"""
    hints: list[str] = []
    root = root_path.resolve()

    branch = _read_git_branch_name(root)
    if branch:
        hints.append(f"- Git 分支: `{branch}`")

    # Python 虚拟环境与常用工具链
    venv_dir: Optional[Path] = None
    py_exe: Optional[str] = None
    for cand_venv, rel_py in (
        (".venv", "Scripts/python.exe"),
        (".venv", "bin/python"),
        ("venv", "Scripts/python.exe"),
        ("venv", "bin/python"),
    ):
        vp = root / cand_venv
        exe = vp / rel_py
        if exe.is_file():
            venv_dir = vp
            py_exe = f"{cand_venv}/{rel_py}"
            break

    pyproject_path = root / "pyproject.toml"
    has_python = bool(
        py_exe
        or pyproject_path.is_file()
        or (root / "requirements.txt").is_file()
        or (root / "setup.py").is_file()
        or (root / "pytest.ini").is_file()
    )
    if has_python:
        installed_tools: set[str] = set()
        if venv_dir is not None:
            for sp in _venv_site_packages_dirs(venv_dir):
                for name in ("pytest", "ruff", "mypy"):
                    if (sp / name).exists() or (sp / f"{name}.py").is_file():
                        installed_tools.add(name)
        py_cmd = py_exe or "python"
        parts = [f"解释器 `{py_cmd}`" if py_exe else "Python 项目"]
        has_pytest_cfg = (root / "pytest.ini").is_file()
        if pyproject_path.is_file():
            try:
                data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    tool_tbl = data.get("tool")
                    if isinstance(tool_tbl, dict) and "pytest" in tool_tbl:
                        has_pytest_cfg = True
            except (OSError, UnicodeError, tomllib.TOMLDecodeError):
                pass
        if "pytest" in installed_tools:
            parts.append(f"测试 `{py_cmd} -m pytest`")
        elif (root / "tests").is_dir():
            if has_pytest_cfg and venv_dir is None:
                parts.append("测试 `pytest` 或 `python -m unittest discover -s tests`")
            else:
                parts.append(f"测试 `{py_cmd} -m unittest discover -s tests`")
        elif has_pytest_cfg:
            parts.append(f"测试 `{py_cmd} -m pytest`")
        extra = [t for t in ("ruff", "mypy") if t in installed_tools]
        if extra:
            parts.append("已安装 " + "/".join(extra))
        hints.append("- Python: " + "，".join(parts))

    # Node / TypeScript
    pkg_json = root / "package.json"
    if pkg_json.is_file():
        if (root / "pnpm-lock.yaml").is_file():
            pm = "pnpm"
        elif (root / "yarn.lock").is_file():
            pm = "yarn"
        elif (root / "bun.lockb").is_file() or (root / "bun.lock").is_file():
            pm = "bun"
        else:
            pm = "npm"
        scripts_hint = ""
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
            if isinstance(scripts, dict):
                picked = [k for k in ("test", "build", "lint", "typecheck", "check") if k in scripts]
                if picked:
                    scripts_hint = "，可用脚本: " + ", ".join(f"`{k}`" for k in picked)
        except (OSError, UnicodeError, json.JSONDecodeError):
            pass
        hints.append(f"- Node/TS: 包管理器 `{pm}`{scripts_hint}")

    if (root / "go.mod").is_file():
        hints.append("- Go: 验证 `go test ./...`")
    if (root / "Cargo.toml").is_file():
        hints.append("- Rust: 验证 `cargo test` / `cargo check`")
    if (root / "pom.xml").is_file():
        hints.append("- Java (Maven): 验证 `mvn test`")
    elif (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
        hints.append("- Java/Kotlin (Gradle): 验证 `gradle test`")
    try:
        if any(root.glob("*.csproj")) or any(root.glob("*.sln")):
            hints.append("- .NET: 验证 `dotnet test`")
    except OSError:
        pass
    if (root / "CMakeLists.txt").is_file():
        hints.append("- CMake: 构建/测试通常使用 `cmake --build` 与 `ctest`")
    elif (root / "Makefile").is_file() and len(hints) < 7:
        hints.append("- 存在 `Makefile`")

    return hints[:8]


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
                    if is_reparse_or_symlink(file_path) and not file_path.resolve().is_relative_to(self.root_path):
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
                    if is_reparse_or_symlink(dir_path):
                        try:
                            if not dir_path.resolve().is_relative_to(self.root_path):
                                continue
                        except OSError:
                            continue
                    elif not dir_path.resolve().is_relative_to(self.root_path):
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
                        if is_reparse_or_symlink(file_path) and not file_path.resolve().is_relative_to(self.root_path):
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
        ]

        toolchain_hints = detect_workspace_toolchain(self.root_path)
        if toolchain_hints:
            lines.append("")
            lines.append("## 开发环境与工具链")
            lines.extend(toolchain_hints)

        lines.append("")
        lines.append("## 文件列表")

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
