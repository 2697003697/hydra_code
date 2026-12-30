"""
用户消息 `@路径` 上下文预读与注入模块。
支持在提示文本中引用工作区文件或目录，经边界校验、忽略规则与预算控制后直接注入当轮上下文。
"""

import re
from pathlib import Path

from .encoding import detect_text_encoding
from .ignore import GitIgnoreMatcher, is_binary_file
from ..security import is_reparse_or_symlink

# 仅在行首、空白或常见中英文分隔符后触发 @ 提及，避免误伤邮箱地址（如 user@example.com）
_MENTION_RE = re.compile(r"(?:^|(?<=[\s，。、；：（）()\[\]【】「」『』,;:!?！？]))@([^\s@\"'<>|`，。、；：！？]+)")
_TRAILING_PUNCT = ",.，。、:：;；)）]】?？!！"


def _resolve_candidate(raw_token: str, root: Path) -> tuple[Path, str] | None:
    """将 `@` 后的原始词解析为位于工作区内的真实路径，越界或不存在则返回 None。"""
    candidates = [raw_token]
    stripped = raw_token.rstrip(_TRAILING_PUNCT)
    if stripped and stripped != raw_token:
        candidates.append(stripped)

    for cand in candidates:
        normalized = cand.replace("\\", "/")
        if not normalized:
            continue
        try:
            target = (root / normalized).resolve()
        except OSError:
            continue
        if not target.is_relative_to(root):
            continue
        if target.exists():
            rel = target.relative_to(root).as_posix() or "."
            return target, rel
    return None


def _format_size(num_chars: int) -> str:
    if num_chars < 1024:
        return f"{num_chars} 字"
    return f"{num_chars / 1024:.1f}KB"


def expand_at_mentions(
    text: str,
    working_dir: str | Path,
    *,
    max_file_chars: int = 12000,
    max_total_chars: int = 24000,
    max_files: int = 8,
) -> tuple[str, list[tuple[str, str]]]:
    """解析并展开文本中的 `@相对路径` 引用，返回 `(展开后文本, [(相对路径, 摘要)])`。"""
    if not text or "@" not in text:
        return text, []

    root = Path(working_dir).resolve()
    matcher = GitIgnoreMatcher(root)
    seen: set[str] = set()
    attached_meta: list[tuple[str, str]] = []
    blocks: list[str] = []
    remaining = max(0, max_total_chars)

    for match in _MENTION_RE.finditer(text):
        if len(seen) >= max_files:
            break
        resolved = _resolve_candidate(match.group(1), root)
        if resolved is None:
            continue
        target, rel = resolved
        if rel in seen:
            continue
        seen.add(rel)

        if target.is_dir():
            if remaining <= 0:
                attached_meta.append((rel + "/", "超出预算"))
                continue
            entries: list[str] = []
            try:
                children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
                for child in children:
                    if is_reparse_or_symlink(child):
                        try:
                            if not child.resolve().is_relative_to(root):
                                continue
                        except OSError:
                            continue
                    child_rel = child.relative_to(root).as_posix()
                    if matcher.is_ignored(child_rel, is_dir=child.is_dir()):
                        continue
                    entries.append(f"{child.name}/" if child.is_dir() else child.name)
                    if len(entries) >= 40:
                        entries.append("...（其余项已省略）")
                        break
            except OSError:
                continue
            listing = "\n".join(entries) if entries else "（空目录）"
            if len(listing) > remaining:
                listing = listing[:remaining] + "\n...（已按总预算截断）"
            remaining -= len(listing)
            blocks.append(f'<directory path="{rel}">\n{listing}\n</directory>')
            attached_meta.append((rel + "/", f"{len(entries)} 项"))
            continue

        if not target.is_file():
            continue
        if is_binary_file(target):
            attached_meta.append((rel, "跳过二进制"))
            continue
        if remaining <= 0:
            attached_meta.append((rel, "超出预算"))
            continue

        limit = min(max_file_chars, remaining)
        try:
            encoding, _ = detect_text_encoding(target)
            with open(target, "r", encoding=encoding, errors="replace") as f:
                content = f.read(limit + 1)
        except OSError:
            continue

        truncated = False
        if len(content) > limit:
            content = content[:limit] + "\n...（内容已按上下文预算截断）"
            truncated = True
        remaining -= min(len(content), limit)
        blocks.append(f'<file path="{rel}">\n{content}\n</file>')
        meta = _format_size(len(content)) + ("，已截断" if truncated else "")
        attached_meta.append((rel, meta))

    if not blocks:
        return text, attached_meta

    attached_section = (
        "\n\n<attached_context>\n"
        + "\n\n".join(blocks)
        + "\n</attached_context>"
    )
    return text + attached_section, attached_meta
