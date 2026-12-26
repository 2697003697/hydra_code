"""
多模型编排共享辅助函数。
"""

import json
import posixpath
import re
import sys
from typing import Optional, Sequence


def clip_head_tail(text: str, limit: int, *, head_ratio: float = 0.6) -> str:
    """按头尾比例截断长文本，同时保留开头概览与结尾结论或报错信息。"""
    if not text or limit <= 0 or len(text) <= limit:
        return text
    if limit < 40:
        return text[:limit]
    ratio = min(max(head_ratio, 0.2), 0.8)
    head_len = int((limit - 28) * ratio)
    tail_len = max(1, limit - 28 - head_len)
    omitted = len(text) - head_len - tail_len
    if omitted <= 0:
        return text
    marker = f"\n... [中间已省略 {omitted} 字符] ...\n"
    if len(marker) + head_len + tail_len > limit:
        avail = max(2, limit - len(marker))
        head_len = max(1, int(avail * ratio))
        tail_len = max(1, avail - head_len)
        omitted = len(text) - head_len - tail_len
        marker = f"\n... [中间已省略 {omitted} 字符] ...\n"
    return text[:head_len] + marker + text[-tail_len:]


def _norm_target_path(path_str: str) -> str:
    p = path_str.strip().replace("\\", "/")
    p = re.sub(r"/+", "/", p)
    p = posixpath.normpath(p)
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    if not p or p == ".":
        return "."
    if sys.platform == "win32":
        p = p.lower()
    return p


def is_within_target_files(rel_path: str, target_files: Sequence[str]) -> bool:
    """校验待写路径是否位于声明的 `target_files` 范围内（禁止 `..` 穿越与反向写父目录）。"""
    if not target_files:
        return True
    rel = _norm_target_path(rel_path)
    if rel == ".." or rel.startswith("../"):
        return False
    for raw_target in target_files:
        target = _norm_target_path(raw_target)
        if target == ".." or target.startswith("../"):
            continue
        if target == "." or rel == target or rel.startswith(target + "/"):
            return True
    return False


def extract_json(text: str) -> Optional[str]:
    """从模型文本响应中提取首个合法 JSON 对象字符串。

    优先检查带 `json` 标记的代码块，其次普通代码块，最后使用感知字符串与转义的
    花括号深度扫描器回退匹配。
    """
    if not text:
        return None
    tagged_blocks: list[str] = []
    plain_blocks: list[str] = []
    for m in re.finditer(r'```(json)?\s*([\s\S]*?)\s*```', text, re.IGNORECASE):
        candidate = m.group(2).strip()
        if m.group(1):
            tagged_blocks.append(candidate)
        else:
            plain_blocks.append(candidate)
    for candidate in tagged_blocks + plain_blocks:
        if not candidate:
            continue
        try:
            if isinstance(json.loads(candidate), dict):
                return candidate
        except json.JSONDecodeError:
            continue

    in_string = False
    escape_next = False
    depth = 0
    start = -1
    for i, c in enumerate(text):
        if in_string:
            if escape_next:
                escape_next = False
            elif c == '\\':
                escape_next = True
            elif c == '"':
                in_string = False
            continue
        if depth > 0 and c == '"':
            in_string = True
        elif c == '{':
            if depth == 0:
                start = i
            depth += 1
        elif c == '}' and depth > 0:
            depth -= 1
            if depth == 0 and start >= 0:
                candidate = text[start:i + 1]
                try:
                    if isinstance(json.loads(candidate), dict):
                        return candidate
                except json.JSONDecodeError:
                    pass
                start = -1
    return None
