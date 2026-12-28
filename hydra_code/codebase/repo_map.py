"""
轻量 AST / 正则符号级 Repo Map 构建器。
Python 文件使用标准库 `ast` 零依赖提取类、核心方法与函数签名；
JS/TS/Go/Rust/Java 等语言使用轻量正则提取顶层声明。
"""

import ast
import re
from pathlib import Path
from typing import Sequence

from .encoding import detect_text_encoding
from .ignore import is_binary_file

_NON_CODE_EXTENSIONS = frozenset({
    ".json", ".yaml", ".yml", ".md", ".txt", ".html", ".css", ".scss",
    ".xml", ".toml", ".sql",
})

_JS_TS_EXTENSIONS = frozenset({".js", ".ts", ".tsx", ".jsx"})
_GO_EXTENSIONS = frozenset({".go"})
_RUST_EXTENSIONS = frozenset({".rs"})
_JVM_CS_EXTENSIONS = frozenset({".java", ".cs", ".kt"})

_JS_TS_DECL_RE = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?"
    r"(class|interface|type|enum|(?:async\s+)?function)\s+([A-Za-z_$][\w$]*)"
)
_GO_DECL_RE = re.compile(
    r"^(?:func\s+(?:\([^)]+\)\s*)?([A-Za-z_]\w*)\s*\(|type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b)"
)
_RUST_DECL_RE = re.compile(
    r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(fn|struct|enum|trait)\s+([A-Za-z_]\w*)"
)
_JVM_CS_DECL_RE = re.compile(
    r"^(?:(?:public|private|protected|internal|abstract|final|static|sealed|open|data)\s+)*"
    r"(class|interface|enum|record|struct)\s+([A-Za-z_]\w*)"
)


def _format_py_args(args: ast.arguments) -> str:
    names: list[str] = []
    for node in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
        names.append(node.arg)
    if args.vararg:
        names.append(f"*{args.vararg.arg}")
    if args.kwarg:
        names.append(f"**{args.kwarg.arg}")
    if len(names) > 5:
        return ", ".join(names[:5]) + ", ..."
    return ", ".join(names)


def _extract_python_symbols(text: str, max_symbols: int) -> list[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []

    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods: list[str] = []
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name == "__init__" or not item.name.startswith("_"):
                        methods.append(item.name)
                        if len(methods) >= 6:
                            break
            if methods:
                symbols.append(f"class {node.name} ({', '.join(methods)})")
            else:
                symbols.append(f"class {node.name}")
        elif isinstance(node, ast.AsyncFunctionDef):
            symbols.append(f"async def {node.name}({_format_py_args(node.args)})")
        elif isinstance(node, ast.FunctionDef):
            symbols.append(f"def {node.name}({_format_py_args(node.args)})")
        if len(symbols) >= max_symbols:
            break
    return symbols


def _extract_regex_symbols(text: str, ext: str, max_symbols: int) -> list[str]:
    symbols: list[str] = []
    for line in text.splitlines():
        if not line or line[0].isspace():
            continue
        if ext in _JS_TS_EXTENSIONS:
            m = _JS_TS_DECL_RE.match(line)
            if m:
                symbols.append(f"{m.group(1)} {m.group(2)}")
        elif ext in _GO_EXTENSIONS:
            m = _GO_DECL_RE.match(line)
            if m:
                if m.group(1):
                    symbols.append(f"func {m.group(1)}")
                elif m.group(2):
                    symbols.append(f"type {m.group(2)}")
        elif ext in _RUST_EXTENSIONS:
            m = _RUST_DECL_RE.match(line)
            if m:
                symbols.append(f"{m.group(1)} {m.group(2)}")
        elif ext in _JVM_CS_EXTENSIONS:
            m = _JVM_CS_DECL_RE.match(line)
            if m:
                symbols.append(f"{m.group(1)} {m.group(2)}")
        if len(symbols) >= max_symbols:
            break
    return symbols


def extract_file_symbols(
    file_path: Path,
    *,
    max_file_bytes: int = 100_000,
    max_symbols_per_file: int = 20,
) -> list[str]:
    """提取单个源码文件的顶层符号摘要，跳过大文件、二进制与语法错误文件。"""
    try:
        if not file_path.is_file() or file_path.stat().st_size > max_file_bytes:
            return []
        if is_binary_file(file_path):
            return []
        encoding, _ = detect_text_encoding(file_path)
        text = file_path.read_text(encoding=encoding, errors="replace")
    except OSError:
        return []

    ext = file_path.suffix.lower()
    if ext == ".py":
        return _extract_python_symbols(text, max_symbols_per_file)
    if ext in _JS_TS_EXTENSIONS | _GO_EXTENSIONS | _RUST_EXTENSIONS | _JVM_CS_EXTENSIONS:
        return _extract_regex_symbols(text, ext, max_symbols_per_file)
    return []


def build_repo_map(
    root_path: Path,
    files: Sequence,
    *,
    max_files: int = 25,
    max_chars: int = 3500,
) -> str:
    """按文件列表优先级生成预算受控的代码符号索引。"""
    lines: list[str] = []
    used = 0
    scanned = 0

    for file_info in files:
        if scanned >= max_files or used >= max_chars:
            break
        rel_path = getattr(file_info, "path", "")
        if not rel_path:
            continue
        ext = Path(rel_path).suffix.lower()
        if ext in _NON_CODE_EXTENSIONS:
            continue
        scanned += 1
        symbols = extract_file_symbols(root_path / rel_path)
        if not symbols:
            continue
        entry = f"- {rel_path}: " + " | ".join(symbols)
        if used + len(entry) + 1 > max_chars:
            if not lines:
                lines.append(entry[:max_chars - 3] + "...")
            else:
                lines.append("...（符号索引已按预算截断）")
            break
        lines.append(entry)
        used += len(entry) + 1

    return "\n".join(lines)
