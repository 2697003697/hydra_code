"""
多模型编排共享辅助函数。
"""

import json
import re
from typing import Optional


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
