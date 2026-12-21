"""
项目级规范文件（HYDRA.md / AGENTS.md / CLAUDE.md）自动发现与加载。
"""

from pathlib import Path

INSTRUCTION_CANDIDATES: tuple[str, ...] = (
    "HYDRA.md",
    ".hydra/HYDRA.md",
    "AGENTS.md",
    "CLAUDE.md",
)


def load_project_instructions(working_dir: Path, max_chars: int = 6000) -> tuple[str, list[str]]:
    """按优先级查找并加载工作区根目录下的首个非空项目规范文件。

    返回 `(格式化 Markdown 文本, [加载的相对路径])`；若未命中则返回 `("", [])`。
    """
    base = working_dir.resolve()
    seen_resolved: set[Path] = set()

    for rel_name in INSTRUCTION_CANDIDATES:
        candidate = base / rel_name
        try:
            resolved = candidate.resolve()
        except OSError:
            continue

        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)

        # 防止软链接越出工作目录
        if base not in resolved.parents:
            continue
        if not resolved.is_file():
            continue

        try:
            content = resolved.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue

        if not content:
            continue

        if max_chars > 0 and len(content) > max_chars:
            content = content[:max_chars] + "\n... [项目规范过长，已截断]"

        block = f"## 项目规范 ({rel_name})\n{content}"
        return block, [rel_name]

    return "", []
