"""命令行安全剖析、高危影响面预演、auto 模式安全白名单与 Git 零侵入安全点。"""

import glob
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Optional

from ..security import resolve_trusted_executable

_SHELL_META_RE = re.compile(r"[|&;><`\n\r]|\$\(")
_REDIR_OP_RE = re.compile(r"(?:^|[\s;])(?:\d?>>?)\s*")
_SIMPLE_READONLY_CMDS = frozenset({
    "pwd", "ls", "dir", "whoami", "hostname", "which", "where", "tree", "uname", "id",
})
_GIT_READONLY_SUBCMDS = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files"})
_GIT_FORBIDDEN_FLAGS = frozenset({"-o", "--output", "--ext-diff"})
_GIT_BRANCH_READONLY_FLAGS = frozenset({
    "-a", "-r", "-v", "-vv", "--all", "--remotes", "--list", "--show-current",
})
_GIT_TAG_READONLY_FLAGS = frozenset({"-l", "--list"})
_GIT_REMOTE_READONLY_FLAGS = frozenset({"-v", "--verbose"})
_VERSION_QUERY_PAIRS = frozenset({
    ("python", "-v"), ("python", "--version"),
    ("python3", "-v"), ("python3", "--version"),
    ("py", "-v"), ("py", "--version"),
    ("node", "-v"), ("node", "--version"),
    ("npm", "-v"), ("npm", "--version"),
    ("git", "--version"),
    ("pytest", "--version"),
    ("go", "version"),
    ("cargo", "--version"),
})
_SUBCOMMAND_PREFIX_TOOLS = frozenset({
    "git", "npm", "pnpm", "yarn", "cargo", "go", "docker", "kubectl", "pip", "uv", "poetry",
})
_WRAPPER_EXES = frozenset({
    "sudo", "doas", "runas", "su", "env", "command", "nohup", "time", "nice", "timeout",
})
_GIT_OPTS_WITH_ARG = frozenset({
    "-c", "-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--exec-path",
})
_DELETE_CMDS = frozenset({
    "rm", "unlink", "rmdir", "rd", "del", "erase", "shred", "srm",
    "remove-item", "ri", "clear-content", "clc", "clear-item", "cli",
    "remove-itemproperty", "rp",
})
_WRITE_OR_MOVE_CMDS = frozenset({
    "mv", "move", "move-item", "mi", "cp", "copy", "copy-item", "cpi",
    "out-file", "set-content", "sc", "add-content", "ac",
})
_SHELL_INTERPRETERS = frozenset({"powershell", "pwsh", "cmd", "bash", "sh", "zsh", "dash"})
_INTERPRETER_EXACT_ONLY_EXES = frozenset({"node", "deno", "bun", "ruby", "perl", "php", "lua"})
_PYTHON_EXES = frozenset({"python", "python3", "py"})
_SAFE_PYTHON_MODULES = frozenset({
    "unittest", "pytest", "py_compile", "compileall", "mypy", "pyright",
    "flake8", "ruff", "pylint",
})
_SAFE_PREFIX_PYTHON_MODULES = _SAFE_PYTHON_MODULES | frozenset({"black", "isort", "json.tool"})
_SENSITIVE_GIT_FILENAMES = frozenset({
    ".env", ".hydra-code", ".netrc", ".npmrc", ".pypirc",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials.json",
})
_SENSITIVE_GIT_SAFE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_SENSITIVE_GIT_EXTS = frozenset({".pem", ".key", ".p12", ".pfx"})


def _git_arg_targets_sensitive_file(tok: str) -> bool:
    candidates = [tok]
    if ":" in tok:
        candidates.append(tok.split(":", 1)[1])
    for cand in candidates:
        name = cand.replace("\\", "/").rsplit("/", 1)[-1].rstrip(". ").lower()
        if not name:
            continue
        if name in _SENSITIVE_GIT_FILENAMES:
            return True
        if name.startswith(".env.") and not name.endswith(_SENSITIVE_GIT_SAFE_SUFFIXES):
            return True
        if any(name.endswith(ext) for ext in _SENSITIVE_GIT_EXTS):
            return True
    return False
_SAFE_NPM_SCRIPTS = frozenset({
    "test", "tests", "lint", "check", "typecheck", "type-check",
    "build", "compile", "format:check", "verify",
})
_SAFE_STANDALONE_RUNNERS = frozenset({
    "pytest", "mypy", "pyright", "flake8", "pylint", "tsc", "eslint", "vitest", "jest", "ctest",
})
_REMOTE_FETCH_EXES = frozenset({
    "curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod",
})
_PIPE_EXEC_TARGETS = frozenset({
    "sh", "bash", "zsh", "dash", "pwsh", "powershell", "iex", "invoke-expression", "cmd",
})
_PYTHON_DELETE_CODE_RE = re.compile(
    r"\b(?:shutil\.rmtree|os\.remove|os\.unlink|os\.rmdir|os\.removedirs|send2trash)\b"
    r"|\.\s*(?:unlink|rmdir)\s*\(",
)
_NODE_DELETE_CODE_RE = re.compile(
    r"\b(?:rmSync|rmdirSync|unlinkSync|fs\.rm|fs\.unlink|fs\.rmdir|promises\.rm|promises\.unlink)\b"
)
_DOTNET_DELETE_RE = re.compile(
    r"\[(?:System\.)?IO\.(?:File|Directory)\]::Delete\b",
    re.IGNORECASE,
)
_SQL_DESTRUCTIVE_RE = re.compile(
    r"\b(?:drop\s+(?:table|database)|truncate\s+table)\b",
    re.IGNORECASE,
)
_VAR_EXPANSION_RE = re.compile(
    r"\$(?:\{[a-zA-Z_][a-zA-Z0-9_:]*\}|[a-zA-Z_][a-zA-Z0-9_:]*)|%[a-zA-Z_][a-zA-Z0-9_]*%"
)
_WIN_ABS_PATH_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_PS_ENV_ASSIGN_RE = re.compile(r"^\$env:([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*[^\s;&|`><$()]+$", re.IGNORECASE)
_POSIX_ENV_ASSIGN_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*=")
_SAFE_PS_ENV_VARS = frozenset({
    "pythondontwritebytecode", "pythonutf8", "pythonioencoding",
    "no_color", "force_color", "ci", "tz", "lc_all", "lang", "term",
})
_WIN_DRIVE_REL_RE = re.compile(r"^[a-zA-Z]:(?![\\/])")
_PS_OPT_SHORT_WITH_ARG = frozenset({"-ep", "-w", "-v", "-wd"})
_PS_OPT_LONG_WITH_ARG = (
    "-executionpolicy", "-windowstyle", "-inputformat", "-outputformat",
    "-version", "-configurationname", "-workingdirectory",
)
_OUTSIDE_ENV_PREFIXES = (
    "~", "$home", "${home}", "$env:userprofile", "$env:home", "$env:systemroot",
    "$env:appdata", "$env:localappdata", "$env:programfiles",
    "%userprofile%", "%appdata%", "%localappdata%", "%systemroot%", "%windir%", "%programfiles%",
)
_PREVIEW_MAX_SCAN = 200
_PREVIEW_MAX_LINES = 15
_SUBPROC_TIMEOUT = 3.0


def _subprocess_no_window_kwargs() -> dict:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _unquote_token(tok: str) -> str:
    s = tok.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _normalize_exe_name(raw: str) -> str:
    name = _unquote_token(raw).replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def tokenize_segment(seg: str) -> list[str]:
    text = (seg or "").strip()
    if not text:
        return []
    try:
        tokens = shlex.split(text, posix=(sys.platform != "win32"))
        return tokens if tokens else []
    except ValueError:
        return text.split()


def _extract_subcommands(text: str, *, honor_single_quotes: bool = True) -> list[str]:
    """提取命令字符串中未处于有效单引号内的 $(...) 与反引号子命令。"""
    subs: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    while i < n:
        ch = text[i]
        if honor_single_quotes and ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            if not (i > 0 and text[i - 1] in ("\\", "`")):
                in_double = not in_double
            i += 1
            continue
        if not in_single and ch == "$" and i + 1 < n and text[i + 1] == "(":
            depth = 1
            start = i + 2
            j = start
            sub_single = False
            sub_double = False
            while j < n and depth > 0:
                c = text[j]
                if honor_single_quotes and c == "'" and not sub_double:
                    sub_single = not sub_single
                elif c == '"' and not sub_single:
                    sub_double = not sub_double
                elif not sub_single and not sub_double:
                    if c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                j += 1
            if depth == 0:
                inner = text[start : j - 1].strip()
                if inner:
                    subs.append(inner)
                i = j
                continue
        # POSIX shell 中双引号内同样会展开反引号子命令
        if not in_single and ch == "`":
            end = text.find("`", i + 1)
            if end > i + 1:
                inner = text[i + 1 : end].strip()
                if inner:
                    subs.append(inner)
                i = end + 1
                continue
        i += 1
    return subs


def _find_matched_brace_spans(text: str, *, honor_single_quotes: bool = True) -> dict[int, int]:
    """仅记录引号外配对闭合的 { ... } 范围，防止未闭合 { 屏蔽后续分段检查。"""
    spans: dict[int, int] = {}
    stack: list[int] = []
    in_single = False
    in_double = False
    for i, ch in enumerate(text):
        if honor_single_quotes and ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            if not (i > 0 and text[i - 1] == "\\" and sys.platform != "win32"):
                in_double = not in_double
        elif not in_single and not in_double:
            if ch == "{":
                stack.append(i)
            elif ch == "}" and stack:
                spans[stack.pop()] = i
    return spans


def _extract_brace_blocks(seg: str, *, honor_single_quotes: bool = True) -> list[str]:
    """提取 PowerShell 脚本块（如 ForEach-Object { ... }）内部语句。"""
    spans = _find_matched_brace_spans(seg, honor_single_quotes=honor_single_quotes)
    blocks: list[str] = []
    i = 0
    n = len(seg)
    while i < n:
        if i in spans:
            end = spans[i]
            inner = seg[i + 1 : end].strip()
            if inner:
                blocks.append(inner)
            i = end + 1
            continue
        i += 1
    return blocks


def split_command_segments(cmd: str, *, honor_single_quotes: bool = True) -> list[str]:
    """引号感知地按复合运算符（;、&&、||、|、&、换行）切分命令行片段。"""
    text = (cmd or "").strip()
    if not text:
        return []
    matched_braces = _find_matched_brace_spans(text, honor_single_quotes=honor_single_quotes)
    segments: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if honor_single_quotes and ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            if not (i > 0 and text[i - 1] == "\\" and sys.platform != "win32"):
                in_double = not in_double
            cur.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if i in matched_braces:
                end = matched_braces[i]
                cur.append(text[i : end + 1])
                i = end + 1
                continue
            # 保留 2>&1 / 1>&2 / >& file，不误切成后台符 &
            if ch == "&" and i > 0 and text[i - 1] == ">":
                cur.append(ch)
                i += 1
                continue
            if ch in (";", "\n", "\r"):
                part = "".join(cur).strip()
                if part:
                    segments.append(part)
                cur = []
                i += 1
                continue
            if ch in ("&", "|"):
                part = "".join(cur).strip()
                if part:
                    segments.append(part)
                cur = []
                if i + 1 < n and text[i + 1] == ch:
                    i += 2
                else:
                    i += 1
                continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        segments.append(tail)
    return segments


def _strip_command_wrappers(tokens: list[str]) -> tuple[list[str], bool]:
    """剥离外层包装命令（env/sudo/timeout 等）及 POSIX 行内环境变量赋值。"""
    idx = 0
    wrapped = False
    n = len(tokens)
    while idx < n:
        if _POSIX_ENV_ASSIGN_RE.match(_unquote_token(tokens[idx])):
            wrapped = True
            idx += 1
            continue
        exe = _normalize_exe_name(tokens[idx])
        if exe == "runas":
            break
        if exe == "su" and any(
            _unquote_token(t) in ("-c", "--command") or _unquote_token(t).startswith("--command=")
            for t in tokens[idx + 1 :]
        ):
            wrapped = True
            break
        if exe not in _WRAPPER_EXES:
            break
        wrapped = True
        idx += 1
        if exe == "env":
            while idx < n:
                tok = _unquote_token(tokens[idx])
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-S", "--split-string") and idx + 1 < n:
                    split_toks = tokenize_segment(_unquote_token(tokens[idx + 1]))
                    tokens = tokens[:idx] + split_toks + tokens[idx + 2 :]
                    n = len(tokens)
                    continue
                if tok.startswith("--split-string="):
                    split_toks = tokenize_segment(_unquote_token(tok.split("=", 1)[1]))
                    tokens = tokens[:idx] + split_toks + tokens[idx + 1 :]
                    n = len(tokens)
                    continue
                if tok.startswith("-") or _POSIX_ENV_ASSIGN_RE.match(tok):
                    if tok in ("-u", "--unset", "-C", "--chdir") and idx + 1 < n:
                        idx += 2
                    else:
                        idx += 1
                else:
                    break
        elif exe in ("sudo", "doas"):
            while idx < n and tokens[idx].startswith("-"):
                opt = tokens[idx]
                if opt in ("-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
        elif exe == "timeout":
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] in ("-s", "--signal", "-k", "--kill-after") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            if idx < n:
                idx += 1
        elif exe == "nice":
            if idx < n and tokens[idx] in ("-n", "--adjustment") and idx + 1 < n:
                idx += 2
            elif idx < n and tokens[idx].startswith("-"):
                idx += 1
        elif exe in ("command", "time"):
            while idx < n and tokens[idx].startswith("-"):
                idx += 1
    return tokens[idx:], wrapped


def _extract_git_subcommand(tokens: list[str]) -> tuple[Optional[str], list[str], bool]:
    """跳过 git 全局选项并返回 `(子命令, 剩余参数, 是否出现全局选项)`。"""
    idx = 1
    saw_global = False
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok in _GIT_OPTS_WITH_ARG:
            saw_global = True
            idx += 2
            continue
        if tok.startswith(("-C", "-c")) and len(tok) > 2:
            saw_global = True
            idx += 1
            continue
        if tok.startswith("--") and "=" in tok:
            saw_global = True
            idx += 1
            continue
        if tok.startswith("-"):
            saw_global = True
            idx += 1
            continue
        return tok.lower(), tokens[idx + 1 :], saw_global
    return None, [], saw_global


def _normalize_ps_flag(tok: str) -> str:
    low = _unquote_token(tok).lower()
    if low.startswith("/"):
        return "-" + low[1:]
    return low


def _is_ps_encoded_flag(tok: str) -> bool:
    low = _normalize_ps_flag(tok)
    if not low.startswith("-"):
        return False
    if low in ("-e", "-ec"):
        return True
    return len(low) >= 3 and "-encodedcommand".startswith(low)


def _is_ps_command_flag(tok: str) -> bool:
    low = _normalize_ps_flag(tok)
    if not low.startswith("-"):
        return False
    return len(low) >= 2 and "-command".startswith(low)


def _is_ps_opt_with_arg(low: str) -> bool:
    if low in _PS_OPT_SHORT_WITH_ARG:
        return True
    return len(low) >= 3 and any(opt.startswith(low) for opt in _PS_OPT_LONG_WITH_ARG)


def _join_quoted_tail(tokens: list[str]) -> str:
    if not tokens:
        return ""
    if len(tokens) == 1:
        return _unquote_token(tokens[0])
    first = tokens[0].strip()
    if first.startswith("'") and not first.endswith("'"):
        parts: list[str] = []
        for tok in tokens:
            parts.append(tok)
            if tok.strip().endswith("'"):
                break
        return _unquote_token(" ".join(parts))
    return " ".join(tokens)


def _extract_nested_shell_payload(tokens: list[str]) -> tuple[Optional[str], bool, bool]:
    """提取 cmd /c|/r、powershell -Command、bash -c、su -c、runas、xargs 内层脚本。

    返回 `(内层载荷, 是否检测到不透明编码命令, 内层是否按单引号解析)`。
    """
    if not tokens:
        return None, False, True
    exe = _normalize_exe_name(tokens[0])
    rest = tokens[1:]

    if exe == "cmd":
        for i, tok in enumerate(rest):
            low = _unquote_token(tok).lower()
            if low in ("/c", "/k", "/r"):
                tail = rest[i + 1 :]
                if not tail:
                    return None, False, False
                if len(tail) == 1:
                    return _unquote_token(tail[0]), False, False
                return " ".join(tail), False, False
            if len(low) > 2 and low[:2] in ("/c", "/k", "/r"):
                raw_tok = _unquote_token(tok)
                head = raw_tok[2:]
                tail = rest[i + 1 :]
                payload = " ".join([head, *tail]).strip() if tail else head.strip()
                return (payload or None), False, False
        return None, False, False

    if exe == "runas":
        idx = 0
        while idx < len(rest) and _unquote_token(rest[idx]).startswith("/"):
            idx += 1
        tail = rest[idx:]
        if not tail:
            return None, False, False
        return " ".join(_unquote_token(t) for t in tail), False, False

    if exe in ("powershell", "pwsh"):
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            low = _normalize_ps_flag(tok)
            if _is_ps_encoded_flag(low):
                return None, True, True
            if _is_ps_command_flag(low):
                tail = rest[idx + 1 :]
                if not tail:
                    return None, False, True
                return _join_quoted_tail(tail), False, True
            if low in ("-file", "-f"):
                return None, False, True
            if _is_ps_opt_with_arg(low):
                idx += 2
                continue
            if low.startswith("-"):
                idx += 1
                continue
            tail = rest[idx:]
            return _join_quoted_tail(tail), False, True
        return None, False, True

    if exe in ("bash", "sh", "zsh", "dash", "su"):
        for i, tok in enumerate(rest):
            raw_tok = _unquote_token(tok)
            if raw_tok.startswith("--command="):
                return _unquote_token(raw_tok.split("=", 1)[1]), False, True
            if raw_tok in ("-c", "--command") or (
                raw_tok.startswith("-") and not raw_tok.startswith("--") and "c" in raw_tok[1:]
            ):
                j = i + 1
                while j < len(rest):
                    nxt = _unquote_token(rest[j])
                    if nxt == "--":
                        j += 1
                        continue
                    if nxt.startswith("-") and not nxt.startswith("--") and j + 1 < len(rest):
                        j += 1
                        continue
                    break
                if j < len(rest):
                    return _join_quoted_tail(rest[j:]), False, True
        return None, False, True

    if exe == "xargs":
        # xargs 短选项区分大小写：-p/-i/-e 不消费后续命令参数
        opts_with_arg = {
            "-I", "-n", "-P", "-L", "-d", "-a", "-s", "-E",
            "--max-args", "--max-procs", "--replace", "--delimiter", "--arg-file",
        }
        idx = 0
        while idx < len(rest):
            tok = _unquote_token(rest[idx])
            if tok == "--":
                idx += 1
                break
            if tok in opts_with_arg:
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            break
        if idx < len(rest):
            return " ".join(rest[idx:]), False, True

    return None, False, True


def _extract_redirection_targets(seg: str) -> list[str]:
    """提取命令行片段中 > / >> 输出重定向的目标路径（排除 2>&1 与空设备）。"""
    targets: list[str] = []
    n = len(seg)
    i = 0
    in_single = False
    in_double = False
    while i < n:
        ch = seg[i]
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double and ch == ">":
            j = i + 1
            if j < n and seg[j] == ">":
                j += 1
            if j < n and seg[j] == "&":
                if j + 1 < n and (seg[j + 1].isdigit() or seg[j + 1] == "-"):
                    i = j + 1
                    continue
                j += 1
                while j < n and seg[j].isspace():
                    j += 1
                if j >= n:
                    break
            while j < n and seg[j].isspace():
                j += 1
            if j >= n:
                break
            if seg[j] in ("'", '"'):
                quote = seg[j]
                end = seg.find(quote, j + 1)
                if end == -1:
                    end = n
                raw_target = seg[j + 1 : end]
                i = end + 1
            else:
                end = j
                while end < n and not seg[end].isspace() and seg[end] not in (";", "&", "|", ">", "<"):
                    end += 1
                raw_target = seg[j:end]
                i = end
            cleaned = raw_target.strip()
            if cleaned and cleaned.lower() not in ("nul", "/dev/null", "&1", "&2"):
                targets.append(cleaned)
            continue
        i += 1
    return targets


def _is_path_outside_workspace(raw_token: str, working_dir: str) -> bool:
    """判断命令行中的路径参数是否疑似指向工作目录之外。"""
    tok = _unquote_token(raw_token).strip()
    if not tok or tok.startswith("-"):
        return False
    low = tok.lower()
    if low in ("nul", "/dev/null", ".", "./", ".\\"):
        return False
    if low.startswith(("http://", "https://", "git@", "ssh://")):
        return False
    for prefix in _OUTSIDE_ENV_PREFIXES:
        if low == prefix or low.startswith(prefix + "/") or low.startswith(prefix + "\\"):
            return True

    if _WIN_DRIVE_REL_RE.match(tok):
        return True

    norm = tok.replace("\\", "/")
    # 排除 git 提交范围（如 HEAD~1..HEAD），仅把真实路径父级跳转视为越界
    has_parent_ref = (
        norm == ".."
        or norm.startswith("../")
        or "/../" in norm
        or norm.endswith("/..")
    )
    is_abs = bool(_WIN_ABS_PATH_RE.match(tok)) or norm.startswith("/")

    if not has_parent_ref and not is_abs:
        return False

    if not working_dir:
        return True

    try:
        base = Path(working_dir).resolve()
        # 含通配符时剥离通配符末段再检查其父目录边界，避免 /* 或 C:\* 退化为相对路径
        check_part = tok
        if "*" in check_part or "?" in check_part:
            wild_idx = min(
                (idx for idx in (check_part.find("*"), check_part.find("?")) if idx != -1)
            )
            prefix_part = check_part[:wild_idx].rstrip("/\\")
            if norm.startswith("/") and not prefix_part:
                check_part = "/"
            elif _WIN_ABS_PATH_RE.match(tok) and len(prefix_part) == 2 and prefix_part[1] == ":":
                check_part = prefix_part + "\\"
            else:
                check_part = prefix_part if prefix_part else "."
        candidate = Path(check_part)
        if not candidate.is_absolute():
            candidate = base / candidate
        resolved = candidate.resolve()
        return resolved != base and base not in resolved.parents
    except OSError:
        return True


def _extract_non_flag_args(tokens: list[str], *, exe: str = "") -> list[str]:
    """提取命令参数中的路径位置参数（支持 PowerShell -Path/-LiteralPath）。"""
    args: list[str] = []
    idx = 1
    n = len(tokens)
    after_double_dash = False
    path_opts = {"-path", "-literalpath", "-destination", "-filepath"}
    skip_val_opts = {"-include", "-exclude", "-filter", "-encoding"}
    while idx < n:
        raw = tokens[idx]
        tok = _unquote_token(raw)
        if after_double_dash:
            args.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_double_dash = True
            idx += 1
            continue
        low = tok.lower()
        if low in path_opts and idx + 1 < n:
            args.append(_unquote_token(tokens[idx + 1]))
            idx += 2
            continue
        if low in skip_val_opts and idx + 1 < n:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        # Windows CMD 风格选项（如 /s、/q、/f），避免与 POSIX 绝对路径 /etc 混淆
        if exe in ("del", "erase", "rmdir", "rd", "copy", "move", "robocopy") and len(tok) <= 4 and tok.startswith("/") and tok[1:].isalpha():
            idx += 1
            continue
        args.append(tok)
        idx += 1
    return args


def _build_delete_amplification_note(args: list[str], working_dir: str) -> str:
    notes: list[str] = []
    if any("*" in a or "?" in a for a in args):
        notes.append("含通配符，可能批量匹配")
    if any(_VAR_EXPANSION_RE.search(a) for a in args):
        notes.append("含变量展开，空变量可能误扩大范围")
    if any(_is_path_outside_workspace(a, working_dir) for a in args):
        notes.append("目标疑似位于工作区之外")
    if not notes:
        return ""
    return "（" + "；".join(notes) + "）"


def _has_short_flag(args: list[str], chars: str) -> bool:
    for tok in args:
        if tok == "--":
            break
        if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            if any(ch in chars for ch in tok[1:]):
                return True
    return False


def _has_forbidden_flag(args: list[str], exact: frozenset[str], prefixes: tuple[str, ...] = ()) -> bool:
    for tok in args:
        if tok == "--":
            break
        if tok in exact:
            return True
        if prefixes and any(tok.startswith(p) for p in prefixes):
            return True
    return False


def _is_git_clean_destructive(rest_clean: list[str]) -> bool:
    has_force = False
    dry_run = False
    saw_no_dry_run = False
    for tok in rest_clean:
        if tok == "--":
            break
        low = tok.lower()
        if len(low) >= 6 and "--no-dry-run".startswith(low):
            dry_run = False
            saw_no_dry_run = True
            continue
        if len(low) >= 3 and "--dry-run".startswith(low):
            dry_run = True
            continue
        if (len(low) >= 3 and "--force".startswith(low)) or low.startswith("--force="):
            has_force = True
            continue
        if low.startswith("-") and not low.startswith("--"):
            for ch in low[1:]:
                if ch == "f":
                    has_force = True
                elif ch == "n":
                    dry_run = True
    return (has_force or saw_no_dry_run) and not dry_run


def _detect_segment_high_risk(
    seg: str,
    tokens: list[str],
    working_dir: str,
) -> Optional[str]:
    if not tokens:
        return None
    exe = _normalize_exe_name(tokens[0])
    rest_unquoted = [_unquote_token(t) for t in tokens[1:]]

    # 远程管道外层不在此单独判断，但 iex / Invoke-Expression 一律判高危
    if exe in ("iex", "invoke-expression"):
        return "动态脚本执行（Invoke-Expression / iex）"

    if _DOTNET_DELETE_RE.search(seg):
        return "PowerShell .NET 直接删除文件/目录"

    if exe in _DELETE_CMDS:
        path_args = _extract_non_flag_args(tokens, exe=exe)
        note = _build_delete_amplification_note(path_args, working_dir)
        if exe in ("clear-content", "clc", "clear-item", "cli", "remove-itemproperty", "rp"):
            return f"命令行清空/移除内容（{tokens[0]}）{note}"
        return f"命令行删除文件/目录（{tokens[0]}）{note}"

    if exe == "robocopy":
        if any(t.lower() in ("/mir", "/purge") for t in rest_unquoted):
            return "镜像同步并清空目标目录多余文件（robocopy /MIR|/PURGE）"

    if exe == "rsync":
        if any(t.lower() == "--delete" or t.lower().startswith("--delete-") for t in rest_unquoted):
            return "同步并删除目标目录文件（rsync --delete）"

    if exe == "find":
        for i, tok in enumerate(rest_unquoted):
            if tok == "-delete":
                return "递归查找并删除文件（find -delete）"
            if tok in ("-exec", "-execdir") and i + 1 < len(rest_unquoted):
                if _normalize_exe_name(rest_unquoted[i + 1]) in ("rm", "unlink", "rmdir", "shred"):
                    return "递归查找并删除文件（find -exec rm）"

    if exe == "git":
        sub, git_rest, _ = _extract_git_subcommand(tokens)
        rest_clean = [_unquote_token(t) for t in git_rest]
        if sub == "reset" and "--hard" in rest_clean:
            return "丢弃未提交修改（git reset --hard）"
        if sub == "clean" and _is_git_clean_destructive(rest_clean):
            return "强制清理未跟踪文件（git clean -f/--force）"
        if sub == "push":
            if (
                any(
                    t in ("--force", "--force-with-lease") or t.startswith("--force-with-lease=")
                    for t in rest_clean
                )
                or _has_short_flag(rest_clean, "f")
            ):
                return "强制推送远程分支（git push --force）"
        if sub == "branch":
            has_del = any(t == "--delete" for t in rest_clean) or _has_short_flag(rest_clean, "d")
            has_force = any(t == "--force" for t in rest_clean) or _has_short_flag(rest_clean, "f")
            if _has_short_flag(rest_clean, "D") or (has_del and has_force):
                return "强制删除 Git 分支（git branch -D）"
        if sub == "checkout":
            if (
                "--" in rest_clean
                or "." in rest_clean
                or "--force" in rest_clean
                or _has_short_flag(rest_clean, "f")
            ):
                return "覆盖工作区未提交改动（git checkout）"
        if sub == "switch":
            if (
                "--force" in rest_clean
                or "--discard-changes" in rest_clean
                or _has_short_flag(rest_clean, "f")
            ):
                return "强制切换分支并可能丢弃改动（git switch -f）"
        if sub == "restore":
            staged_only = any(t in ("-S", "--staged") for t in rest_clean) and not any(
                t in ("-W", "--worktree") for t in rest_clean
            )
            if not staged_only:
                return "丢弃工作区未提交改动（git restore）"
        if sub == "rm":
            return "从仓库与工作区删除文件（git rm）"
        if sub == "stash" and rest_clean and rest_clean[0].lower() in ("drop", "clear"):
            return f"丢弃 Git 暂存记录（git stash {rest_clean[0].lower()}）"

    if exe in _PYTHON_EXES:
        for i, tok in enumerate(rest_unquoted):
            if tok == "--":
                break
            if tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and tok.endswith("c")):
                if i + 1 < len(rest_unquoted) and _PYTHON_DELETE_CODE_RE.search(rest_unquoted[i + 1]):
                    return "Python 单行脚本包含文件删除操作"
            elif tok.startswith("-c") and len(tok) > 2:
                if _PYTHON_DELETE_CODE_RE.search(tok[2:]):
                    return "Python 单行脚本包含文件删除操作"

    if exe == "node":
        for i, tok in enumerate(rest_unquoted):
            if tok == "--":
                break
            if tok in ("-e", "--eval") or (
                tok.startswith("-") and not tok.startswith("--") and "e" in tok[1:]
            ):
                if i + 1 < len(rest_unquoted) and _NODE_DELETE_CODE_RE.search(rest_unquoted[i + 1]):
                    return "Node 单行脚本包含文件删除操作"
            elif tok.startswith(("--eval=", "-e=")):
                if _NODE_DELETE_CODE_RE.search(tok.split("=", 1)[1]):
                    return "Node 单行脚本包含文件删除操作"

    if exe.startswith("mkfs") or exe == "diskpart":
        return "磁盘/文件系统底层写入"
    if exe == "format" and any(re.match(r"^[a-zA-Z]:$", t) for t in rest_unquoted):
        return "磁盘/文件系统底层格式化"
    if exe == "dd" and any(t.lower().startswith("if=") for t in rest_unquoted):
        return "磁盘/文件系统底层写入（dd）"
    if exe == "cipher" and any(t.lower().startswith("/w") for t in rest_unquoted):
        return "磁盘空闲空间擦除（cipher /w）"
    if exe in ("shutdown", "reboot", "halt", "poweroff"):
        return "关机或重启系统"
    if exe == "chmod" and any(t in ("-R", "--recursive") for t in rest_unquoted) and "777" in rest_unquoted:
        return "递归修改系统权限（chmod -R 777）"
    if exe == "chown" and any(t in ("-R", "--recursive") for t in rest_unquoted):
        return "递归修改文件属主（chown -R）"
    if exe == "icacls" and any(
        t.lower().startswith(("/grant", "/deny", "/remove", "/reset", "/inheritance:r"))
        for t in rest_unquoted
    ):
        return "修改文件系统访问控制列表（icacls）"

    if _SQL_DESTRUCTIVE_RE.search(seg) and exe not in ("git", "pytest", "echo"):
        return "破坏性数据库操作（DROP/TRUNCATE）"

    # 输出重定向越出工作目录
    for target in _extract_redirection_targets(seg):
        if _is_path_outside_workspace(target, working_dir):
            return f"命令重定向写入目标位于工作区之外（{target}）"

    # 写入/移动/复制命令目标越出工作目录
    if exe in _WRITE_OR_MOVE_CMDS:
        path_args = _extract_non_flag_args(tokens, exe=exe)
        outside = [a for a in path_args if _is_path_outside_workspace(a, working_dir)]
        if outside:
            return f"命令写/移目标位于工作区之外（{outside[0]}）"

    return None


def _collect_inspected_segments(
    cmd: str,
    *,
    max_depth: int = 4,
) -> tuple[list[tuple[str, list[str]]], bool, bool]:
    """展开复合命令、子命令、脚本块与嵌套壳，返回 `(段列表, 是否含编码命令, 是否含远程管道执行)`。"""
    collected: list[tuple[str, list[str]]] = []
    has_encoded = False
    has_remote_pipe = False

    def _walk(text: str, depth: int, *, honor_single_quotes: bool) -> None:
        nonlocal has_encoded, has_remote_pipe
        if depth > max_depth or not text.strip():
            return

        segs = split_command_segments(text, honor_single_quotes=honor_single_quotes)
        pipe_exes: list[str] = []
        for seg in segs:
            toks = tokenize_segment(seg)
            inner_toks, _ = _strip_command_wrappers(toks)
            if inner_toks:
                pipe_exes.append(_normalize_exe_name(inner_toks[0]))
        if "|" in text and any(e in _REMOTE_FETCH_EXES for e in pipe_exes) and any(
            e in _PIPE_EXEC_TARGETS for e in pipe_exes
        ):
            has_remote_pipe = True

        for seg in segs:
            toks = tokenize_segment(seg)
            inner_toks, _ = _strip_command_wrappers(toks)
            collected.append((seg, inner_toks))

            for sub in _extract_subcommands(seg, honor_single_quotes=honor_single_quotes):
                _walk(sub, depth + 1, honor_single_quotes=honor_single_quotes)

            for block in _extract_brace_blocks(seg, honor_single_quotes=honor_single_quotes):
                _walk(block, depth + 1, honor_single_quotes=True)

            nested_payload, is_encoded, payload_sq = _extract_nested_shell_payload(inner_toks)
            if is_encoded:
                has_encoded = True
            if nested_payload:
                _walk(nested_payload, depth + 1, honor_single_quotes=payload_sq)

    _walk(cmd, 0, honor_single_quotes=(sys.platform != "win32"))
    return collected, has_encoded, has_remote_pipe


def assess_command_risk(
    cmd: str,
    working_dir: str = "",
    *,
    background: bool = False,
) -> tuple[str, str]:
    """评估终端命令的风险级别，返回 `(readonly|standard|high, 原因)`。"""
    text = (cmd or "").strip()
    if not text:
        return "standard", ""

    segments, has_encoded, has_remote_pipe = _collect_inspected_segments(text)
    if has_encoded:
        return "high", "PowerShell 编码命令执行（-EncodedCommand 无法静态审查内容）"
    if has_remote_pipe:
        return "high", "管道执行远程脚本"

    for seg, tokens in segments:
        reason = _detect_segment_high_risk(seg, tokens, working_dir)
        if reason:
            return "high", reason

    if background:
        return "standard", ""
    if is_readonly_command(text, working_dir):
        return "readonly", ""
    return "standard", ""


def resolve_readonly_command(cmd: str, working_dir: str = "") -> Optional[list[str]]:
    """校验纯只读命令并绑定到受信任绝对路径可执行文件，返回可直接 exec 的参数列表。"""
    text = (cmd or "").strip()
    if not text or _SHELL_META_RE.search(text):
        return None

    tokens = tokenize_segment(text)
    if not tokens:
        return None
    _, has_wrapper = _strip_command_wrappers(tokens)
    if has_wrapper:
        return None

    raw_exe = _unquote_token(tokens[0])
    # 拒绝显式路径或脚本后缀，避免只读免确认执行工作区文件或经 cmd.exe 解释批处理脚本
    if not raw_exe or any(ch in raw_exe for ch in ("/", "\\", ":", ".")):
        return None
    exe = raw_exe.lower()
    args = [_unquote_token(t) for t in tokens[1:]]

    allowed = False
    if exe in _SIMPLE_READONLY_CMDS:
        # hostname 带参数在 Linux 上用于修改主机名，不能归为只读
        if exe == "hostname" and args:
            return None
        allowed = True
    elif len(args) == 1:
        second = args[0].lower()
        if (exe, second) in _VERSION_QUERY_PAIRS:
            if exe in _PYTHON_EXES and args[0] == "-v":
                return None
            allowed = True
    if not allowed and exe == "git" and args:
        sub = args[0].lower()
        rest = args[1:]
        if sub in _GIT_READONLY_SUBCMDS:
            for tok in rest:
                low = tok.lower()
                if low in _GIT_FORBIDDEN_FLAGS or low.startswith(("--output=", "--ext-diff=")):
                    return None
                if sub == "diff" and (low == "--no-index" or low.startswith("--no-index=")):
                    return None
                if sub == "show" and _git_arg_targets_sensitive_file(tok):
                    return None
            allowed = True
        elif sub == "branch":
            allowed = all(tok.lower() in _GIT_BRANCH_READONLY_FLAGS for tok in rest)
        elif sub == "tag":
            allowed = all(tok.lower() in _GIT_TAG_READONLY_FLAGS for tok in rest)
        elif sub == "remote":
            allowed = all(tok.lower() in _GIT_REMOTE_READONLY_FLAGS for tok in rest)

    if not allowed:
        return None

    resolved = resolve_trusted_executable(exe, working_dir=working_dir, win_exts=(".exe", ".com"))
    if resolved is None:
        return None
    return [str(resolved), *args]


def is_readonly_command(cmd: str, working_dir: str = "") -> bool:
    """判断终端命令是否为可绑定到受信任二进制的纯只读查询命令。"""
    return resolve_readonly_command(cmd, working_dir) is not None


def _is_safe_single_segment(seg: str, working_dir: str) -> bool:
    """判断单个无重定向命令段是否属于 auto 模式可免确认放行的常用开发/验证命令。"""
    clean = seg.strip()
    if not clean:
        return False
    env_match = _PS_ENV_ASSIGN_RE.match(clean)
    if env_match:
        return env_match.group(1).lower() in _SAFE_PS_ENV_VARS
    honor_sq = sys.platform != "win32"
    if _extract_redirection_targets(clean) or _extract_subcommands(clean, honor_single_quotes=honor_sq):
        return False
    if is_readonly_command(clean, working_dir):
        return True

    tokens = tokenize_segment(clean)
    if not tokens:
        return False
    inner, has_wrapper = _strip_command_wrappers(tokens)
    if has_wrapper or not inner:
        return False

    exe = _normalize_exe_name(inner[0])
    if exe in _SHELL_INTERPRETERS or exe in _DELETE_CMDS or exe == "runas":
        return False

    rest = [_unquote_token(t) for t in inner[1:]]
    if any(_is_path_outside_workspace(t, working_dir) for t in rest):
        return False

    if exe == "pylint":
        return not _has_forbidden_flag(
            rest,
            frozenset({"--init-hook", "--load-plugins", "--rcfile"}),
            ("--init-hook=", "--load-plugins=", "--rcfile="),
        )

    if exe in _SAFE_STANDALONE_RUNNERS:
        return True

    if exe == "ruff":
        return bool(rest) and rest[0].lower() in ("check", "version", "--version")

    if exe in ("black", "isort"):
        return any(t in ("--check", "--diff") for t in rest)

    if exe in _PYTHON_EXES:
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok in ("-B", "-u", "-E", "-s", "-S", "-O", "-OO"):
                idx += 1
                continue
            if tok in ("-W", "-X") and idx + 1 < len(rest):
                idx += 2
                continue
            break
        if idx + 1 < len(rest) and rest[idx] == "-m":
            mod = rest[idx + 1].lower()
            mod_args = rest[idx + 2 :]
            if mod == "pylint":
                return not _has_forbidden_flag(
                    mod_args,
                    frozenset({"--init-hook", "--load-plugins", "--rcfile"}),
                    ("--init-hook=", "--load-plugins=", "--rcfile="),
                )
            if mod in _SAFE_PYTHON_MODULES:
                return True
            if mod == "pip" and mod_args:
                return mod_args[0].lower() in ("list", "show", "check", "freeze", "--version")
        return False

    if exe == "node":
        if not rest or rest[0] not in ("--check", "-c", "--test", "--version", "-v"):
            return False
        return not _has_forbidden_flag(
            rest,
            frozenset({"-e", "--eval", "-p", "--print", "-r", "--require", "--import", "--loader", "--experimental-loader"}),
            ("--eval=", "-e=", "--print=", "-p=", "--require=", "--import=", "--loader=", "--experimental-loader="),
        )

    if exe in ("npm", "pnpm", "yarn"):
        if not rest:
            return False
        sub = rest[0].lower()
        if sub in ("test", "t", "ls", "list", "outdated", "--version", "-v"):
            return True
        if sub == "run" and len(rest) >= 2:
            return rest[1].lower() in _SAFE_NPM_SCRIPTS
        return False

    if exe == "npx":
        if not rest:
            return False
        tool = _normalize_exe_name(rest[0])
        if tool in ("tsc", "eslint", "vitest", "jest"):
            return True
        if tool == "prettier" and "--check" in rest[1:]:
            return True
        return False

    if exe == "go":
        if not rest:
            return False
        sub = rest[0].lower()
        if sub not in ("test", "vet", "build", "version", "env", "list"):
            return False
        if _has_forbidden_flag(
            rest[1:],
            frozenset({"-exec", "--exec", "-toolexec", "--toolexec"}),
            ("-exec=", "--exec=", "-toolexec=", "--toolexec="),
        ):
            return False
        if sub == "env" and (
            _has_forbidden_flag(rest[1:], frozenset({"-w", "-u"}))
            or any("=" in t and not t.startswith("-") for t in rest[1:])
        ):
            return False
        return True

    if exe == "cargo":
        if not rest:
            return False
        sub = rest[0].lower()
        if sub in ("test", "check", "clippy", "build", "metadata", "--version"):
            return True
        if sub == "fmt" and "--check" in rest[1:]:
            return True
        return False

    if exe == "dotnet":
        return bool(rest) and rest[0].lower() in ("test", "build", "--info", "--version")

    if exe in ("mvn", "gradle", "gradlew"):
        return bool(rest) and all(
            t.startswith("-") or t.lower() in ("test", "compile", "check", "build", "verify", "clean")
            for t in rest
        ) and "clean" not in {t.lower() for t in rest}

    if exe == "cmake":
        return bool(rest) and rest[0] in ("--build", "--version")

    if exe == "make":
        if _has_forbidden_flag(
            rest,
            frozenset({"--eval", "-e", "-f", "--file", "--makefile", "-C", "--directory"}),
            ("--eval=", "--file=", "--makefile=", "--directory="),
        ) or _has_short_flag(rest, "efC"):
            return False
        return bool(rest) and all(t.startswith("-") or t.lower() in ("test", "check", "build", "lint") for t in rest)

    if exe == "git":
        sub, git_rest, saw_global = _extract_git_subcommand(inner)
        if saw_global or not sub:
            return False
        git_clean = [_unquote_token(t) for t in git_rest]
        if sub in ("add", "commit"):
            return True
        if sub == "fetch":
            return not _has_forbidden_flag(
                git_clean,
                frozenset({"--upload-pack", "--exec"}),
                ("--upload-pack=", "--exec="),
            )
        if sub == "switch":
            return (
                not _has_forbidden_flag(git_clean, frozenset({"-f", "--force", "--discard-changes", "-C"}))
                and not _has_short_flag(git_clean, "fC")
            )
        if sub == "branch":
            return (
                not _has_forbidden_flag(git_clean, frozenset({"-d", "-D", "--delete", "-f", "--force", "-M", "--move"}))
                and not _has_short_flag(git_clean, "dDfM")
            )
        if sub == "stash":
            return not git_clean or git_clean[0].lower() in ("list", "show", "push")
        return False

    return False


def is_auto_safe_command(cmd: str, working_dir: str = "") -> bool:
    """auto 模式下仅放行无高危、无重定向、无动态子表达式且每段均命中白名单的开发/验证命令。"""
    text = (cmd or "").strip()
    if not text:
        return False
    risk_level, _ = assess_command_risk(text, working_dir)
    if risk_level == "high":
        return False
    if risk_level == "readonly":
        return True
    honor_sq = sys.platform != "win32"
    if (
        ">" in text
        or "`" in text
        or "{" in text
        or "}" in text
        or _extract_subcommands(text, honor_single_quotes=honor_sq)
    ):
        return False
    segments = split_command_segments(text, honor_single_quotes=honor_sq)
    if not segments:
        return False
    return all(_is_safe_single_segment(seg, working_dir) for seg in segments)


def extract_command_prefix(cmd: str) -> str:
    """提取用于会话级放行的安全命令前缀（包装器、全局选项或复杂语法均退回精确命令）。"""
    text = (cmd or "").strip()
    if not text or _SHELL_META_RE.search(text):
        return ""
    tokens = tokenize_segment(text)
    if not tokens:
        return ""
    _, has_wrapper = _strip_command_wrappers(tokens)
    if has_wrapper:
        return ""
    exe = _normalize_exe_name(tokens[0])
    if not exe or exe in _SHELL_INTERPRETERS or exe in _DELETE_CMDS or exe == "runas":
        return ""
    if exe in _INTERPRETER_EXACT_ONLY_EXES:
        return ""
    if exe in _PYTHON_EXES:
        if len(tokens) >= 3 and _unquote_token(tokens[1]) == "-m":
            mod = _unquote_token(tokens[2])
            if mod in _SAFE_PREFIX_PYTHON_MODULES:
                return f"{exe} -m {mod}"
        return ""
    if exe == "git":
        sub, _, saw_global = _extract_git_subcommand(tokens)
        if saw_global or not sub:
            return ""
        return f"git {sub}"
    if exe in _SUBCOMMAND_PREFIX_TOOLS:
        if len(tokens) < 2 or _unquote_token(tokens[1]).startswith("-"):
            return ""
        return f"{exe} {_unquote_token(tokens[1]).lower()}"
    return exe


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


def _scan_dir_summary(dir_path: Path, base: Path) -> tuple[int, int, int, bool, list[str]]:
    """有界扫描目录，返回 `(文件数, 子目录数, 总字节, 是否截断, 前 N 项相对路径)`。"""
    file_count = 0
    dir_count = 0
    total_bytes = 0
    truncated = False
    samples: list[str] = []
    seen = 0
    try:
        for root, dirs, files in os.walk(dir_path, followlinks=False):
            dirs.sort()
            files.sort()
            root_p = Path(root)
            for d in dirs:
                dir_count += 1
                seen += 1
                if len(samples) < _PREVIEW_MAX_LINES:
                    p = root_p / d
                    try:
                        samples.append(p.relative_to(base).as_posix() + "/")
                    except ValueError:
                        samples.append(str(p) + "/")
                if seen >= _PREVIEW_MAX_SCAN:
                    truncated = True
                    return file_count, dir_count, total_bytes, truncated, samples
            for f in files:
                file_count += 1
                seen += 1
                fp = root_p / f
                try:
                    if not fp.is_symlink():
                        total_bytes += fp.stat().st_size
                except OSError:
                    pass
                if len(samples) < _PREVIEW_MAX_LINES:
                    try:
                        samples.append(fp.relative_to(base).as_posix())
                    except ValueError:
                        samples.append(str(fp))
                if seen >= _PREVIEW_MAX_SCAN:
                    truncated = True
                    return file_count, dir_count, total_bytes, truncated, samples
    except OSError:
        pass
    return file_count, dir_count, total_bytes, truncated, samples


def preview_delete_file_impact(target: str, working_dir: str) -> tuple[list[str], list[tuple[str, str]]]:
    """为 delete_file 确认框生成影响统计与受影响路径预览。"""
    details: list[str] = []
    preview: list[tuple[str, str]] = []
    if not isinstance(target, str) or not target.strip():
        return details, preview
    try:
        base = Path(working_dir).resolve()
        p = Path(target)
        if not p.is_absolute():
            p = base / p
        resolved = p.resolve()
    except OSError:
        return details, preview

    if resolved != base and base not in resolved.parents:
        details.append("安全警告：目标路径位于工作目录之外（执行时将被拒绝）")
        return details, preview
    if not resolved.exists():
        details.append("目标状态：路径不存在")
        return details, preview

    if resolved.is_dir():
        files, dirs, total_bytes, truncated, samples = _scan_dir_summary(resolved, base)
        suffix = "（超过 200 项，仅统计前 200 项）" if truncated else ""
        details.append(f"影响范围：目录，包含 {files} 个文件、{dirs} 个子目录（约 {_format_bytes(total_bytes)}）{suffix}")
        details.append("恢复保障：将移入隔离回收区，支持 /undo 无损恢复")
        for item in samples:
            preview.append((f"- {item}", "red"))
        if files + dirs > len(samples):
            preview.append((f"... 其余 {files + dirs - len(samples)} 项已省略", "dim"))
    else:
        try:
            size = resolved.stat().st_size
            details.append(f"影响范围：单个文件（{_format_bytes(size)}）")
        except OSError:
            details.append("影响范围：单个文件")
        details.append("恢复保障：将移入隔离回收区，支持 /undo 无损恢复")
    return details, preview


def _preview_git_clean(tokens: list[str], working_dir: str) -> tuple[list[str], list[tuple[str, str]]]:
    """严格白名单构造 git clean --dry-run，禁止透传 --no-dry-run/--forc 等未知选项。"""
    _, git_rest, saw_global = _extract_git_subcommand(tokens)
    if saw_global:
        return ["预演提示：命令含 git 全局选项，已跳过本地预演，请人工核对影响范围"], []
    safe_opts: list[str] = []
    pathspecs: list[str] = []
    after_dd = False
    idx = 0
    while idx < len(git_rest):
        tok = _unquote_token(git_rest[idx])
        if after_dd:
            pathspecs.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_dd = True
            idx += 1
            continue
        if tok in ("-q", "--quiet"):
            # 静默只影响显示。预演依赖 stdout 列出目标，不能沿用它。
            idx += 1
            continue
        if tok in ("-e", "--exclude") and idx + 1 < len(git_rest):
            safe_opts.extend([tok, _unquote_token(git_rest[idx + 1])])
            idx += 2
            continue
        if tok.startswith("--exclude="):
            safe_opts.append(tok)
            idx += 1
            continue
        if tok.startswith("-") and not tok.startswith("--"):
            allowed_short = "".join(ch for ch in tok[1:] if ch in "dxX")
            if allowed_short:
                safe_opts.append("-" + allowed_short)
            idx += 1
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        pathspecs.append(tok)
        idx += 1
    git_bin = resolve_trusted_executable("git", working_dir=working_dir, win_exts=(".exe", ".com"))
    if git_bin is None:
        return [], []
    dry_args = [str(git_bin), "-c", "clean.requireForce=true", "clean", *safe_opts, "--dry-run"]
    if pathspecs:
        dry_args.extend(["--", *pathspecs])
    try:
        proc = subprocess.run(
            dry_args,
            cwd=working_dir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SUBPROC_TIMEOUT,
            **_subprocess_no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return [], []
    if proc.returncode != 0:
        return [], []
    removed = [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip()
    ]
    if not removed:
        return ["预演结果（git clean -n）：当前没有将被清理的未跟踪文件"], []
    details = [f"预演结果（git clean -n）：预计删除 {len(removed)} 项未跟踪文件/目录"]
    preview = [(f"- {line}", "red") for line in removed[:_PREVIEW_MAX_LINES]]
    if len(removed) > _PREVIEW_MAX_LINES:
        preview.append((f"... 其余 {len(removed) - _PREVIEW_MAX_LINES} 项已省略", "dim"))
    return details, preview


def _preview_git_dirty_status(working_dir: str) -> tuple[list[str], list[tuple[str, str]]]:
    git_bin = resolve_trusted_executable("git", working_dir=working_dir, win_exts=(".exe", ".com"))
    if git_bin is None:
        return [], []
    try:
        proc = subprocess.run(
            [str(git_bin), "status", "--short"],
            cwd=working_dir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SUBPROC_TIMEOUT,
            **_subprocess_no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return [], []
    if proc.returncode != 0:
        return [], []
    dirty = [line.rstrip() for line in proc.stdout.splitlines() if line.strip() and not line.startswith("??")]
    if not dirty:
        return ["预演结果（git status）：当前无已跟踪的未提交修改"], []
    details = [f"预演结果（git status）：当前有 {len(dirty)} 项已跟踪修改可能被丢弃"]
    preview = [(f"- {line}", "red") for line in dirty[:_PREVIEW_MAX_LINES]]
    if len(dirty) > _PREVIEW_MAX_LINES:
        preview.append((f"... 其余 {len(dirty) - _PREVIEW_MAX_LINES} 项已省略", "dim"))
    return details, preview


def preview_command_impact(cmd: str, working_dir: str) -> tuple[list[str], list[tuple[str, str]]]:
    """为高危删除或 Git 丢弃类命令生成只读影响面预演，供确认面板展示。"""
    text = (cmd or "").strip()
    if not text or not working_dir:
        return [], []

    details: list[str] = []
    preview: list[tuple[str, str]] = []
    segments, _, _ = _collect_inspected_segments(text)
    base = Path(working_dir).resolve()
    saw_delete = False
    saw_git_dirty = False

    for _, tokens in segments:
        if not tokens:
            continue
        exe = _normalize_exe_name(tokens[0])

        if exe == "git":
            sub, git_rest, _ = _extract_git_subcommand(tokens)
            rest_clean = [_unquote_token(t) for t in git_rest]
            if sub == "clean" and _is_git_clean_destructive(rest_clean):
                d, p = _preview_git_clean(tokens, working_dir)
                details.extend(d)
                preview.extend(p)
            elif (
                (sub == "reset" and "--hard" in rest_clean)
                or (sub == "checkout" and "--" in rest_clean)
                or (sub == "restore" and not (
                    any(t in ("-S", "--staged") for t in rest_clean)
                    and not any(t in ("-W", "--worktree") for t in rest_clean)
                ))
            ) and not saw_git_dirty:
                saw_git_dirty = True
                d, p = _preview_git_dirty_status(working_dir)
                details.extend(d)
                preview.extend(p)
            continue

        if exe not in _DELETE_CMDS:
            continue
        saw_delete = True
        path_args = _extract_non_flag_args(tokens, exe=exe)
        for arg in path_args:
            if _VAR_EXPANSION_RE.search(arg):
                preview.append((f"[!] 含未展开变量：{arg}（空变量可能导致误删更大范围）", "red"))
                continue
            if _is_path_outside_workspace(arg, working_dir):
                preview.append((f"[!] 目标位于工作目录之外：{arg}", "red"))
                continue
            if "*" in arg or "?" in arg:
                pattern = arg if Path(arg).is_absolute() else str(base / arg)
                matches: list[Path] = []
                truncated = False
                for hit in glob.iglob(pattern, recursive=("**" in arg)):
                    matches.append(Path(hit))
                    if len(matches) >= _PREVIEW_MAX_SCAN:
                        truncated = True
                        break
                if matches:
                    suffix = "+" if truncated else ""
                    details.append(f"通配符预演（{arg}）：命中 {len(matches)}{suffix} 项")
                    for m in matches[: _PREVIEW_MAX_LINES - len(preview) if len(preview) < _PREVIEW_MAX_LINES else 0]:
                        try:
                            rel = m.resolve().relative_to(base).as_posix()
                        except (OSError, ValueError):
                            rel = str(m)
                        tag = "/" if m.is_dir() else ""
                        preview.append((f"- {rel}{tag}", "red"))
                    if len(matches) > _PREVIEW_MAX_LINES:
                        preview.append((f"... 通配符其余 {len(matches) - _PREVIEW_MAX_LINES} 项已省略", "dim"))
                else:
                    details.append(f"通配符预演（{arg}）：当前未匹配到任何本地路径")
                continue

            try:
                p = Path(arg)
                if not p.is_absolute():
                    p = base / p
                resolved = p.resolve()
            except OSError:
                continue
            if not resolved.exists():
                continue
            try:
                rel = resolved.relative_to(base).as_posix()
            except ValueError:
                rel = str(resolved)
            if resolved.is_dir():
                files, dirs, total_bytes, truncated, samples = _scan_dir_summary(resolved, base)
                suffix = "（超过 200 项）" if truncated else ""
                details.append(f"待删目录 {rel}/：{files} 个文件、{dirs} 个子目录（约 {_format_bytes(total_bytes)}）{suffix}")
                for item in samples:
                    if len(preview) < _PREVIEW_MAX_LINES:
                        preview.append((f"- {item}", "red"))
            else:
                try:
                    sz = _format_bytes(resolved.stat().st_size)
                    preview.append((f"- {rel} ({sz})", "red"))
                except OSError:
                    preview.append((f"- {rel}", "red"))

    if saw_delete:
        details.append("安全提示：命令行删除不走 /undo 检查点；若仅删除工作区文件，建议拒绝并改用 delete_file。")
    return details, preview[: _PREVIEW_MAX_LINES + 5]


def _has_git_dir_in_ancestors(working_dir: str) -> bool:
    try:
        cur = Path(working_dir).resolve()
    except OSError:
        return False
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            return True
    return False


def create_git_safety_snapshot(working_dir: str) -> Optional[tuple[str, str]]:
    """在执行已批准的高危命令前创建零侵入 Git 恢复点（不改工作区与 stash 栈）。"""
    if not working_dir or not _has_git_dir_in_ancestors(working_dir):
        return None
    git_bin = resolve_trusted_executable("git", working_dir=working_dir, win_exts=(".exe", ".com"))
    if git_bin is None:
        return None
    try:
        stash_proc = subprocess.run(
            [str(git_bin), "stash", "create", "hydra-safety-before-high-risk"],
            cwd=working_dir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SUBPROC_TIMEOUT,
            **_subprocess_no_window_kwargs(),
        )
        if stash_proc.returncode == 0:
            full_hash = stash_proc.stdout.strip()
            if full_hash:
                return full_hash[:12], "stash"
        head_proc = subprocess.run(
            [str(git_bin), "rev-parse", "--short=12", "HEAD"],
            cwd=working_dir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SUBPROC_TIMEOUT,
            **_subprocess_no_window_kwargs(),
        )
        if head_proc.returncode == 0:
            head_hash = head_proc.stdout.strip()
            if head_hash:
                return head_hash, "head"
    except (OSError, subprocess.SubprocessError):
        return None
    return None
