"""
Hydra Code 的国际化（i18n）支持。
支持中文和英文两种语言。
"""

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class Language(Enum):
    ZH = "zh"
    EN = "en"


@dataclass
class I18N:
    lang: Language = Language.ZH

    MESSAGES: dict[str, dict[Language, str]] = None

    def __post_init__(self):
        self.MESSAGES = {
            "help_commands": {
                Language.ZH: "命令列表",
                Language.EN: "Available Commands",
            },
            "help_roles": {
                Language.ZH: "角色定义",
                Language.EN: "Role Definitions",
            },
            "cmd_help": {
                Language.ZH: "显示帮助信息",
                Language.EN: "Show help message",
            },
            "cmd_roles": {
                Language.ZH: "显示当前模型角色配置",
                Language.EN: "Show role configurations",
            },
            "cmd_config": {
                Language.ZH: "显示当前配置",
                Language.EN: "Show current configuration",
            },
            "cmd_clear": {
                Language.ZH: "清除对话历史",
                Language.EN: "Clear conversation history",
            },
            "cmd_context": {
                Language.ZH: "显示当前代码上下文",
                Language.EN: "Show codebase context",
            },
            "cmd_status": {
                Language.ZH: "显示当前状态",
                Language.EN: "Show collaboration status",
            },
            "cmd_lang": {
                Language.ZH: "切换语言",
                Language.EN: "Switch language",
            },
            "cmd_model": {
                Language.ZH: "管理模型配置",
                Language.EN: "Manage models",
            },
            "cmd_yes": {
                Language.ZH: "开启/关闭自动确认",
                Language.EN: "Enable/disable auto-approve",
            },
            "auto_approve_enabled": {
                Language.ZH: "自动确认模式已启用",
                Language.EN: "Auto-approve mode enabled",
            },
            "auto_approve_disabled": {
                Language.ZH: "自动确认模式已禁用",
                Language.EN: "Auto-approve mode disabled",
            },
            "cmd_exit": {
                Language.ZH: "退出程序",
                Language.EN: "Exit the application",
            },
            "config_file": {
                Language.ZH: "配置文件",
                Language.EN: "Config file",
            },
            "default_role": {
                Language.ZH: "默认角色",
                Language.EN: "Default role",
            },
            "working_directory": {
                Language.ZH: "工作目录",
                Language.EN: "Working directory",
            },
            "role_config": {
                Language.ZH: "角色配置",
                Language.EN: "Role Configuration",
            },
            "not_configured": {
                Language.ZH: "未配置",
                Language.EN: "Not configured",
            },
            "config_title": {
                Language.ZH: "配置",
                Language.EN: "Configuration",
            },
            "roles_title": {
                Language.ZH: "角色配置",
                Language.EN: "Role Configuration",
            },
            "role_fast": {
                Language.ZH: "Fast (快速)",
                Language.EN: "Fast",
            },
            "role_pro": {
                Language.ZH: "Pro (专业)",
                Language.EN: "Pro",
            },
            "role_sonnet": {
                Language.ZH: "Sonnet (代码)",
                Language.EN: "Sonnet",
            },
            "role_opus": {
                Language.ZH: "Opus (思考)",
                Language.EN: "Opus",
            },
            "model_title": {
                Language.ZH: "可用模型列表",
                Language.EN: "Available Models",
            },
            "model_usage": {
                Language.ZH: "用法: /model list 或 /model use <role> <model_name>",
                Language.EN: "Usage: /model list OR /model use <role> <model_name>",
            },
            "role_fast_desc": {
                Language.ZH: "任务分析与分发，快速响应",
                Language.EN: "Task analysis & routing, quick responses",
            },
            "role_pro_desc": {
                Language.ZH: "项目规划与核心代码编写",
                Language.EN: "Code architecture & core development",
            },
            "role_sonnet_desc": {
                Language.ZH: "深度推理与问题解决",
                Language.EN: "Deep reasoning & problem solving",
            },
            "role_opus_desc": {
                Language.ZH: "工具调用与中文任务",
                Language.EN: "Tool calls & Chinese tasks",
            },
            "use_exit": {
                Language.ZH: "使用 /exit 退出",
                Language.EN: "Use /exit to quit",
            },
            "cleared": {
                Language.ZH: "对话已清空",
                Language.EN: "Conversation cleared",
            },
            "unknown_command": {
                Language.ZH: "未知命令",
                Language.EN: "Unknown command",
            },
            "type_help": {
                Language.ZH: "输入 /help 查看可用命令",
                Language.EN: "Type /help for available commands",
            },
            "no_api_keys": {
                Language.ZH: "没有配置任何 API 密钥",
                Language.EN: "No API keys configured",
            },
            "run_init": {
                Language.ZH: "运行 'hydra --init' 创建配置文件",
                Language.EN: "Run 'hydra --init' to create a config file",
            },
            "created_config": {
                Language.ZH: "已创建示例配置文件",
                Language.EN: "Created sample config at",
            },
            "edit_config": {
                Language.ZH: "请编辑文件并添加您的 API 密钥",
                Language.EN: "Please edit the file and add your API keys",
            },
            "analyzing_codebase": {
                Language.ZH: "分析代码库...",
                Language.EN: "Analyzing codebase...",
            },
            "codebase_context": {
                Language.ZH: "代码库上下文",
                Language.EN: "Codebase Context",
            },
            "collaboration_status": {
                Language.ZH: "协作状态",
                Language.EN: "Collaboration Status",
            },
            "collaboration_not_active": {
                Language.ZH: "协作系统未激活",
                Language.EN: "Collaboration system not active",
            },
            "phase": {
                Language.ZH: "阶段",
                Language.EN: "Phase",
            },
            "agents": {
                Language.ZH: "代理",
                Language.EN: "Agents",
            },
            "language_switched": {
                Language.ZH: "语言已切换为中文",
                Language.EN: "Language switched to English",
            },
            "current_language": {
                Language.ZH: "当前语言",
                Language.EN: "Current language",
            },
        }

    def t(self, key: str) -> str:
        msg = self.MESSAGES.get(key, {})
        return msg.get(self.lang, key)

    def set_language(self, lang: Language):
        self.lang = lang

    def toggle_language(self) -> Language:
        if self.lang == Language.ZH:
            self.lang = Language.EN
        else:
            self.lang = Language.ZH
        return self.lang


_i18n: Optional[I18N] = None


def get_i18n() -> I18N:
    global _i18n
    if _i18n is None:
        _i18n = I18N()
    return _i18n


def t(key: str) -> str:
    return get_i18n().t(key)
