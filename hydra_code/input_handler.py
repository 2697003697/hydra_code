"""
基于 prompt_toolkit 的增强终端输入处理器。
支持多行粘贴不拆包、Alt+Enter / Ctrl+J 换行、持久化历史以及 / 命令与 @ 文件补全。
当 prompt_toolkit 不可用或非 TTY 环境时自动降级回 Rich Prompt。
"""

import os
import re
from pathlib import Path
from typing import Iterable, Optional

from .codebase.ignore import GitIgnoreMatcher
from .config import Config
from .orchestration.roles import ModelRole
from .reasoning import INHERIT_REASONING_LEVEL, STANDARD_REASONING_LEVELS

SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/help", "显示帮助信息"),
    ("/new", "原地开启新会话"),
    ("/roles", "显示模型角色配置"),
    ("/config", "显示当前配置"),
    ("/clear", "清空对话历史"),
    ("/context", "显示工作区上下文"),
    ("/status", "显示协作状态"),
    ("/memory", "显示记忆统计"),
    ("/stats", "显示 API 与 Token 统计"),
    ("/plan", "只读规划模式（/plan 切换或 /plan <需求>）"),
    ("/compact", "使用经济模型压缩对话上下文"),
    ("/diff", "预览最近一轮文件变更"),
    ("/undo", "回滚最近的文件变更"),
    ("/sessions", "列出已保存的会话"),
    ("/resume", "恢复历史会话"),
    ("/fast", "切换到 Fast 单模型"),
    ("/pro", "切换到 Pro 单模型"),
    ("/sonnet", "切换到 Sonnet 单模型"),
    ("/opus", "切换到 Opus 单模型"),
    ("/leader", "切换到 Leader 主从模式"),
    ("/parallel", "切换到 Parallel 并行模式"),
    ("/auto", "切换到 Auto 自动路由模式"),
    ("/model", "管理模型绑定与思考配置（list / use / think / role-think）"),
    ("/think", "设置会话思考强度（统一或按角色）"),
    ("/key", "安全管理模型 API 密钥（status / set / delete）"),
    ("/yes", "切换自动确认"),
    ("/exit", "退出程序"),
)

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.formatted_text import FormattedText
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.output import ColorDepth

    _PROMPT_TOOLKIT_AVAILABLE = True
except ImportError:
    PromptSession = None  # type: ignore[assignment]
    Completer = object  # type: ignore[assignment,misc]
    Completion = None  # type: ignore[assignment]
    FormattedText = None  # type: ignore[assignment]
    FileHistory = None  # type: ignore[assignment]
    KeyBindings = None  # type: ignore[assignment]
    ColorDepth = None  # type: ignore[assignment]
    _PROMPT_TOOLKIT_AVAILABLE = False


def build_prompt_message(
    mode_label: str,
    auto_approve: bool = False,
    plan_mode: bool = False,
    *,
    reasoning_tag: str = "",
    no_color: bool = False,
):
    """构建带当前模式、思考覆盖、规划态与自动确认状态的输入提示符。"""
    parts = [mode_label]
    if reasoning_tag:
        parts.append(reasoning_tag)
    if plan_mode:
        parts.append("规划")
    if auto_approve:
        parts.append("自动确认")
    tag = f"[{' | '.join(parts)}]"
    if no_color or bool(os.environ.get("NO_COLOR", "")) or FormattedText is None:
        return f"{tag} > "
    return FormattedText([
        ("ansicyan", tag),
        ("", " "),
        ("ansigreen bold", ">"),
        ("", " "),
    ])


def is_prompt_toolkit_available() -> bool:
    """检查当前环境是否已安装 prompt_toolkit。"""
    return _PROMPT_TOOLKIT_AVAILABLE


def _collect_workspace_files(working_dir: Path, prefix: str, limit: int = 30) -> list[str]:
    """扫描工作区中匹配前缀的相对文件路径（遵循 .gitignore 规则）。"""
    base = working_dir.resolve()
    matcher = GitIgnoreMatcher(base)
    normalized_prefix = prefix.replace("\\", "/")
    while normalized_prefix.startswith("./"):
        normalized_prefix = normalized_prefix[2:]
    normalized_prefix = normalized_prefix.lstrip("/").lower()
    matched: list[str] = []

    for root, dirs, files in os.walk(base):
        from .security import is_reparse_or_symlink

        root_path = Path(root)
        kept_dirs = []
        for d in dirs:
            dir_path = root_path / d
            if is_reparse_or_symlink(dir_path):
                try:
                    if not dir_path.resolve().is_relative_to(base):
                        continue
                except OSError:
                    continue
            rel_dir = dir_path.relative_to(base).as_posix()
            if matcher.is_ignored(rel_dir, is_dir=True):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for name in sorted(files):
            file_path = root_path / name
            if is_reparse_or_symlink(file_path):
                try:
                    if not file_path.resolve().is_relative_to(base):
                        continue
                except OSError:
                    continue
            rel_posix = file_path.relative_to(base).as_posix()
            if matcher.is_ignored(rel_posix, is_dir=False):
                continue
            if not normalized_prefix or normalized_prefix in rel_posix.lower():
                matched.append(rel_posix)
                if len(matched) >= limit:
                    return matched
    return matched


class HydraCompleter(Completer):  # type: ignore[misc]
    """斜杠命令、子参数与 `@工作区文件` 补全器。"""

    def __init__(self, working_dir: Path, config: Config):
        self.working_dir = working_dir
        self.config = config

    def iter_suggestions(self, text_before_cursor: str) -> list[tuple[str, int, str]]:
        """计算补全候选 `(插入文本, 替换负偏移, 说明)`（便于无 TTY 单元测试）。"""
        stripped = text_before_cursor.lstrip()

        # 1. 斜杠命令及二级参数补全
        if stripped.startswith("/") and not text_before_cursor.startswith(" "):
            parts = stripped.split()
            ends_with_space = text_before_cursor.endswith(" ")

            if len(parts) == 1 and not ends_with_space:
                prefix = parts[0].lower()
                return [
                    (cmd, -len(prefix), desc)
                    for cmd, desc in SLASH_COMMANDS
                    if cmd.startswith(prefix)
                ]

            cmd = parts[0].lower()
            if cmd == "/leader":
                current = "" if ends_with_space else parts[-1].lower()
                if (len(parts) == 1 and ends_with_space) or len(parts) == 2:
                    return [
                        (role.value, -len(current), "指定 Leader 角色")
                        for role in ModelRole
                        if role.value.startswith(current)
                    ]

            if cmd == "/model":
                if (len(parts) == 1 and ends_with_space) or (len(parts) == 2 and not ends_with_space):
                    current = "" if ends_with_space else parts[1].lower()
                    return [
                        (sub, -len(current), desc)
                        for sub, desc in (
                            ("list", "列出可用模型"),
                            ("use", "切换角色绑定的模型"),
                            ("think", "配置模型思考协议与档位映射"),
                            ("role-think", "设置角色永久默认思考强度"),
                        )
                        if sub.startswith(current)
                    ]
                if len(parts) >= 2 and parts[1].lower() == "use":
                    if (len(parts) == 2 and ends_with_space) or (len(parts) == 3 and not ends_with_space):
                        current = "" if ends_with_space else parts[2].lower()
                        return [
                            (role.value, -len(current), "角色名")
                            for role in ModelRole
                            if role.value.startswith(current)
                        ]
                    if (len(parts) == 3 and ends_with_space) or (len(parts) == 4 and not ends_with_space):
                        current = "" if ends_with_space else parts[3]
                        return [
                            (name, -len(current), profile.model_name or "模型")
                            for name, profile in self.config.models.items()
                            if name.startswith(current)
                        ]
                if len(parts) >= 2 and parts[1].lower() == "think":
                    if (len(parts) == 2 and ends_with_space) or (len(parts) == 3 and not ends_with_space):
                        current = "" if ends_with_space else parts[2]
                        return [
                            (name, -len(current), profile.model_name or "模型")
                            for name, profile in self.config.models.items()
                            if name.startswith(current)
                        ]
                    if (len(parts) == 3 and ends_with_space) or (len(parts) == 4 and not ends_with_space):
                        current = "" if ends_with_space else parts[3].lower()
                        return [
                            (sub, -len(current), desc)
                            for sub, desc in (
                                ("preset", "设置思考协议预设"),
                                ("default", "设置模型默认思考强度"),
                                ("field", "设置自定义字段路径"),
                                ("set", "设置档位映射值"),
                                ("del", "删除自定义映射项"),
                            )
                            if sub.startswith(current)
                        ]
                if len(parts) >= 2 and parts[1].lower() == "role-think":
                    if (len(parts) == 2 and ends_with_space) or (len(parts) == 3 and not ends_with_space):
                        current = "" if ends_with_space else parts[2].lower()
                        return [
                            (role.value, -len(current), "角色名")
                            for role in ModelRole
                            if role.value.startswith(current)
                        ]
                    if (len(parts) == 3 and ends_with_space) or (len(parts) == 4 and not ends_with_space):
                        current = "" if ends_with_space else parts[3].lower()
                        levels = [INHERIT_REASONING_LEVEL, *STANDARD_REASONING_LEVELS, *self.config.get_all_custom_reasoning_levels()]
                        return [
                            (lvl, -len(current), "思考强度")
                            for lvl in levels
                            if lvl.lower().startswith(current)
                        ]

            if cmd in ("/think", "/reasoning"):
                custom = self.config.get_all_custom_reasoning_levels()
                level_candidates = [INHERIT_REASONING_LEVEL, *STANDARD_REASONING_LEVELS, *custom]
                if (len(parts) == 1 and ends_with_space) or (len(parts) == 2 and not ends_with_space):
                    current = "" if ends_with_space else parts[1].lower()
                    items = [(lvl, "设置统一思考强度") for lvl in level_candidates]
                    items.append(("reset", "重置所有思考强度覆盖"))
                    items.extend((role.value, "按角色单独设置") for role in ModelRole)
                    return [
                        (val, -len(current), desc)
                        for val, desc in items
                        if val.lower().startswith(current)
                    ]
                if len(parts) >= 2 and parts[1].lower() in {r.value for r in ModelRole}:
                    if (len(parts) == 2 and ends_with_space) or (len(parts) == 3 and not ends_with_space):
                        current = "" if ends_with_space else parts[2].lower()
                        return [
                            (lvl, -len(current), "角色思考强度")
                            for lvl in level_candidates
                            if lvl.lower().startswith(current)
                        ]

            if cmd == "/key":
                if (len(parts) == 1 and ends_with_space) or (len(parts) == 2 and not ends_with_space):
                    current = "" if ends_with_space else parts[1].lower()
                    return [
                        (sub, -len(current), desc)
                        for sub, desc in (
                            ("status", "查看凭据存储状态"),
                            ("set", "加密保存模型 API 密钥"),
                            ("delete", "删除已保存的密钥"),
                        )
                        if sub.startswith(current)
                    ]
                if len(parts) >= 2 and parts[1].lower() in ("set", "delete"):
                    if (len(parts) == 2 and ends_with_space) or (len(parts) == 3 and not ends_with_space):
                        current = "" if ends_with_space else parts[2]
                        return [
                            (name, -len(current), profile.model_name or "模型")
                            for name, profile in self.config.models.items()
                            if name.startswith(current)
                        ]
            if cmd not in ("/plan", "/compact") or (len(parts) == 1 and not ends_with_space):
                return []

        # @文件路径补全，分隔符与后端展开及 Web 端保持一致
        at_match = re.search(
            r"(?:^|[\s，。、；：（）()\[\]【】「」『』,;:!?！？])@([^\s@\"'<>|`，。、；：！？]*)$",
            text_before_cursor,
        )
        if at_match:
            file_prefix = at_match.group(1)
            files = _collect_workspace_files(self.working_dir, file_prefix, limit=30)
            return [(rel, -len(file_prefix), "工作区文件") for rel in files]

        return []

    def get_completions(self, document, complete_event) -> Iterable:
        if Completion is None:
            return
        for text, start_pos, meta in self.iter_suggestions(document.text_before_cursor):
            yield Completion(text, start_position=start_pos, display_meta=meta)


def create_prompt_session(
    working_dir: Path,
    config: Config,
    *,
    no_color: bool = False,
) -> Optional[object]:
    """创建配置好的 PromptSession；若 prompt_toolkit 不可用则返回 None。"""
    if not _PROMPT_TOOLKIT_AVAILABLE:
        return None

    from .config import get_config_path

    history_path = get_config_path().parent / ".hydra-code-history"
    history_path.parent.mkdir(parents=True, exist_ok=True)
    kb = KeyBindings()

    @kb.add("enter")
    def _handle_enter(event) -> None:
        event.current_buffer.validate_and_handle()

    @kb.add("c-j")
    def _handle_newline(event) -> None:
        event.current_buffer.insert_text("\n")

    @kb.add("escape", "enter")
    def _handle_alt_enter(event) -> None:
        event.current_buffer.insert_text("\n")

    kwargs: dict = {
        "history": FileHistory(str(history_path)),
        "completer": HydraCompleter(working_dir, config),
        "complete_while_typing": False,
        "multiline": True,
        "key_bindings": kb,
        "prompt_continuation": "... ",
    }
    if (no_color or bool(os.environ.get("NO_COLOR", ""))) and ColorDepth is not None:
        kwargs["color_depth"] = ColorDepth.MONOCHROME
    return PromptSession(**kwargs)
