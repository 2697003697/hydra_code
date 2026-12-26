"""
Hydra Code 的主 CLI 入口点。
"""

import argparse
import asyncio
import getpass
import json
import os
import sys
import time
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from rich.box import ROUNDED
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

from .chat import ChatSession
from .config import (
    Config,
    create_sample_config,
    get_config_path,
    load_config,
    load_config_with_error,
    save_config,
)
from .codebase import get_smart_context
from .input_handler import build_prompt_message, create_prompt_session, is_prompt_toolkit_available
from .orchestration import ModelRole, ROLE_PROFILES
from . import __version__, session_store, stats
from .credentials import credential_store
from .ui import configure_console, console, ui

# 记录原始 Prompt.ask 底层函数，避免 classmethod 每次绑定生成新对象且兼容测试 patch Prompt.ask
_ORIG_PROMPT_ASK_FUNC = getattr(Prompt.ask, "__func__", Prompt.ask)


def _is_prompt_ask_patched() -> bool:
    return getattr(Prompt.ask, "__func__", Prompt.ask) is not _ORIG_PROMPT_ASK_FUNC


def print_help():
    """打印交互命令帮助面板。"""
    help_text = """
[bold]命令列表:[/bold]
  [cyan]/help[/cyan]        - 显示帮助信息
  [cyan]/new[/cyan]         - 原地开启新会话
  [cyan]/roles[/cyan]       - 显示当前模型角色配置
  [cyan]/config[/cyan]      - 显示当前配置
  [cyan]/clear[/cyan]       - 清除对话历史
  [cyan]/context[/cyan]     - 显示当前代码上下文
  [cyan]/status[/cyan]      - 显示协作状态
  [cyan]/memory[/cyan]      - 记忆统计
  [cyan]/fast[/cyan]        - Fast 轻量经济档
  [cyan]/pro[/cyan]         - Pro 均衡主力档
  [cyan]/sonnet[/cyan]      - Sonnet 强编码调试档
  [cyan]/opus[/cyan]        - Opus 旗舰统筹档
  [cyan]/parallel[/cyan]    - 多模型分批并行协作
  [cyan]/leader \\[role][/cyan] - Leader 主从协作（默认：opus，支持按需澄清与环路检测）
  [cyan]/auto[/cyan]        - 自动路由协作
  [cyan]/stats[/cyan]       - API 调用、Token 与费用统计（本轮 + 会话累计）
  [cyan]/plan \\[需求][/cyan] - 只读规划模式（无参数切换开关，带需求生成方案并确认执行）
  [cyan]/compact \\[重点][/cyan] - 优先调用经济模型语义压缩对话上下文
  [cyan]/diff[/cyan]        - 查看最近一轮文件变更 Diff
  [cyan]/undo \\[n] \\[--force][/cyan] - 回滚最近的文件变更（支持外部修改检测）
  [cyan]/sessions \\[--all][/cyan] - 列出已保存的会话（默认仅当前目录）
  [cyan]/resume \\[id] \\[--all][/cyan] - 恢复历史会话（默认仅当前目录）
  [cyan]/model[/cyan]       - 管理模型配置（list / use）
  [cyan]/key \\[cmd][/cyan]  - 安全管理 API 密钥（status / set <model> / delete <model>）
  [cyan]/yes[/cyan]         - 开启/关闭全量自动确认
  [cyan]/exit[/cyan]        - 退出程序

[bold]工具确认（三级风险策略）:[/bold]
  本地只读工具默认免确认；常规修改工具 [cyan][Y/a/n][/cyan]（回车=本次，a=本会话允许此类，n=拒绝）。
  高危操作（删除文件/目录、高危命令）强制红色预警 [cyan][y/N][/cyan]，回车默认拒绝。
  hydra 或模式命令加 [cyan]-y/--yes[/cyan] 开启全量自动确认，仅本次会话有效。

[bold]输入与补全:[/bold]
  支持多行粘贴（不拆包）、[cyan]Alt+Enter / Ctrl+J[/cyan] 换行、[cyan]Tab[/cyan] 补全命令与 [cyan]@文件[/cyan]（提交时自动预读注入）。
  非交互管道模式：例如 [cyan]git diff | hydra "审查改动"[/cyan]；评测导出：[cyan]hydra --output-format json "任务"[/cyan]。

[bold]角色与模式说明:[/bold]
  [yellow]Fast[/yellow]    - 轻量经济档：路由分类、简单问答、搜索、小改动与测试
  [yellow]Pro[/yellow]     - 均衡主力档：常规功能实现、重构与单元测试
  [yellow]Sonnet[/yellow]  - 强编码调试档：复杂实现、跨模块重构与返工升级
  [yellow]Opus[/yellow]    - 旗舰统筹档：架构设计、Leader 审查、Parallel 规划修复与整合
  [yellow]Parallel[/yellow]- 多模型分批并行协作（强模型规划/修复/整合）
  [yellow]Leader[/yellow]  - 强 Leader 规划审查 + 经济 Worker 执行
  [yellow]Auto[/yellow]    - 自动按复杂度/领域/意图/策略分流
"""
    console.print(Panel(help_text, title=Text("帮助", style="bold cyan"), title_align="left", border_style="cyan", box=ROUNDED, padding=(0, 1)))


def get_role_name(role: ModelRole) -> str:
    """获取角色的显示名称。"""
    role_names = {
        ModelRole.FAST: "Fast (轻量经济档)",
        ModelRole.PRO: "Pro (均衡主力档)",
        ModelRole.SONNET: "Sonnet (强编码调试档)",
        ModelRole.OPUS: "Opus (旗舰统筹档)",
    }
    return role_names.get(role, role.value)


def get_role_description(role: ModelRole) -> str:
    """获取角色的梯队定位说明（直接复用 ROLE_PROFILES）。"""
    return ROLE_PROFILES.get(role, "")


def print_roles(config: Config):
    """以表格形式展示各角色的模型配置。"""
    table = Table(title="角色配置", show_header=True, header_style="bold cyan")
    table.add_column("角色配置", style="yellow")
    table.add_column("角色定义", style="green")
    table.add_column("模型", style="green")

    for role in ModelRole:
        _, _, model_name, _, max_tokens = config.get_role_config(role.value)
        info = model_name or "未配置"
        if max_tokens:
            info += f"\n（最大 Token：{max_tokens}）"

        table.add_row(
            f"{get_role_name(role)}\n({role.value})",
            get_role_description(role),
            info,
        )

    console.print(table)


def show_config(
    config: Config,
    *,
    auto_approve: bool | None = None,
    working_dir: Path | str | None = None,
    max_turns: int | None = None,
):
    """展示当前配置（未传覆盖项时显示配置文件默认值）。"""
    if auto_approve is None:
        auto_approve = config.auto_approve
    if working_dir is None:
        working_dir = config.working_directory or Path.cwd()
    if max_turns is None:
        max_turns = config.max_turns
    max_turns_label = "不限（非交互默认 50）" if max_turns <= 0 else str(max_turns)
    config_text = f"""
[bold]配置:[/bold]
  配置文件: [cyan]{get_config_path()}[/cyan]
  默认模式: [cyan]{config.default_work_mode}[/cyan]
  最大 Token: [cyan]{config.max_tokens}[/cyan]
  最大轮数: [cyan]{max_turns_label}[/cyan]
  温度: [cyan]{config.temperature}[/cyan]
  自动确认: [cyan]{auto_approve}[/cyan]
  单模型模式: [cyan]{config.single_model_mode}[/cyan]
  工作目录: [cyan]{working_dir}[/cyan]

[bold]角色配置:[/bold]
"""
    for role in ModelRole:
        _, _, model_name, _, max_tokens = config.get_role_config(role.value)
        if not model_name:
            model_name = "未配置"
        config_text += f"  {get_role_name(role)} ({role.value}): {model_name}"
        if max_tokens:
            config_text += f"（最大 Token：{max_tokens}）"
        config_text += "\n"

    console.print(Panel(config_text, title=Text("配置", style="bold cyan"), title_align="left", border_style="cyan", box=ROUNDED, padding=(0, 1)))


def show_context(working_dir: Path):
    """扫描并展示工作区轻量上下文。"""
    console.print("\n[dim]- 分析代码库...[/dim]")
    context = get_smart_context(working_dir)
    console.print(Panel(
        Text(context.get_lightweight_context()),
        title=Text("代码库上下文", style="bold cyan"),
        title_align="left",
        border_style="cyan",
        box=ROUNDED,
        padding=(0, 1),
    ))


def show_models(config: Config):
    """展示模型库中已定义的全部模型。"""
    table = Table(title="可用模型列表", show_header=True, header_style="bold cyan")
    table.add_column("模型名", style="yellow")
    table.add_column("服务商", style="green")
    table.add_column("详情", style="white")

    if not config.models:
        console.print("[yellow]配置文件的 models 中尚未定义任何模型。[/yellow]")
        return

    for name, model in config.models.items():
        info = f"模型：{model.model_name}"
        if model.description:
            info += f"\n说明：{model.description}"
        if model.base_url:
            info += f"\n地址：{model.base_url}"
        if model.max_tokens:
            info += f"\n最大 Token：{model.max_tokens}"
        sec = config.get_model_secret_info(name)
        if sec["configured"]:
            info += f"\n凭据：已配置 ({sec['source']} · {sec['hint']})"
        elif sec["ref"]:
            info += f"\n凭据：未找到 ({sec['ref']})"
        else:
            info += f"\n凭据：未配置（运行 /key set {name} 设置）"

        table.add_row(name, model.provider, info)

    console.print(table)
    console.print("\n[dim]用法: /model list 或 /model use <role> <model_name> | /key set <model_name>[/dim]")


def show_credentials_status(config: Config) -> None:
    """展示当前本机加密后端与各模型/内联角色的脱敏凭据状态。"""
    backend_info = credential_store.get_backend_info()
    console.print(
        f"[cyan]当前默认凭据存储后端：[/cyan]{backend_info['backend']}"
        f"（Windows DPAPI: {'可用' if backend_info['dpapi_available'] else '不可用'}，"
        f"keyring: {'可用' if backend_info['keyring_available'] else '不可用'}）"
    )
    table = Table(title="凭据状态（脱敏）", show_header=True, header_style="bold cyan")
    table.add_column("条目", style="yellow")
    table.add_column("引用", style="dim")
    table.add_column("状态", style="green")
    table.add_column("脱敏提示", style="white")

    has_row = False
    for name in config.models:
        sec = config.get_model_secret_info(name)
        status = "已配置" if sec["configured"] else "未配置"
        table.add_row(f"model:{name}", sec["ref"] or "-", status, sec["hint"] or "-")
        has_row = True
    for role_name, role_cfg in config.role_configs.items():
        if role_cfg.use_model or not role_cfg.model_name:
            continue
        sec = config.get_role_secret_info(role_name)
        status = "已配置" if sec["configured"] else "未配置"
        table.add_row(f"role:{role_name}", sec["ref"] or "-", status, sec["hint"] or "-")
        has_row = True
    if not has_row:
        console.print("[dim]暂无模型定义，可先在 ~/.hydra-code 或 hydra web 工作台中添加模型。[/dim]")
        return
    console.print(table)
    console.print("[dim]用法: /key status | /key set <model_name> | /key delete <model_name>[/dim]")


def _create_session(
    config: Config,
    working_dir: Path,
    auto_approve: bool | None,
    *,
    max_turns: int | None = None,
    interactive: bool | None = None,
) -> ChatSession:
    """创建会话并应用仅本次会话有效的覆盖项（不修改 config 对象）。"""
    session = ChatSession(config, str(working_dir), max_turns=max_turns, interactive=interactive)
    if auto_approve is not None:
        session.auto_approve = auto_approve
    return session


def show_latest_diff(session: ChatSession) -> None:
    """渲染最近一轮检查点的文件变更统一 Diff。"""
    diffs = session.coordinator.tool_registry.checkpoints.get_latest_diff(session.working_dir)
    if not diffs:
        console.print("[dim]当前没有可展示的文件变更记录。[/dim]")
        return

    status_labels = {
        "created": ("新建", "green"),
        "modified": ("修改", "yellow"),
        "deleted": ("删除", "red"),
        "skipped": ("跳过", "dim"),
    }
    for rel_path, status, diff_lines in diffs:
        label, color = status_labels.get(status, (status, "cyan"))
        body = Text()
        for idx, line in enumerate(diff_lines[:120]):
            if idx > 0:
                body.append("\n")
            if line.startswith(("+++", "---")):
                style = "dim"
            elif line.startswith("+"):
                style = "green"
            elif line.startswith("-"):
                style = "red"
            elif line.startswith("@@"):
                style = "cyan"
            else:
                style = "dim"
            body.append(line, style=style)
        if len(diff_lines) > 120:
            body.append(f"\n... 其余 {len(diff_lines) - 120} 行已省略", style="dim")
        console.print(Panel(
            body,
            title=Text.assemble((label, f"bold {color}"), " ", (rel_path, "white")),
            title_align="left",
            border_style=color,
            box=ROUNDED,
            padding=(0, 1),
        ))


def show_saved_sessions(working_dir: Path, *, include_all: bool = False) -> None:
    """以表格列出已保存的会话摘要，默认仅显示当前工作目录并提示损坏文件。"""
    sessions, corrupted = session_store.list_sessions_with_report(
        working_dir=None if include_all else str(working_dir),
        limit=20,
    )
    if corrupted:
        preview = ", ".join(corrupted[:5])
        suffix = f" 等 {len(corrupted)} 个" if len(corrupted) > 5 else f"（{len(corrupted)} 个）"
        console.print(
            f"提示：检测到损坏的会话文件已跳过{suffix}: {preview}",
            style="yellow",
            markup=False,
        )
    if not sessions:
        if include_all:
            console.print("[dim]暂无已保存的历史会话。[/dim]")
        else:
            console.print("[dim]当前工作目录暂无已保存的历史会话（使用 /sessions --all 查看全部目录）。[/dim]")
        return

    title = "已保存会话（全部目录）" if include_all else "已保存会话（当前目录）"
    table = Table(title=title, show_header=True, header_style="bold cyan")
    table.add_column("编号", style="yellow", width=5)
    table.add_column("会话 ID", style="cyan")
    table.add_column("模式", style="green", width=10)
    table.add_column("消息数", width=6)
    table.add_column("更新时间", style="dim")
    if include_all:
        table.add_column("工作目录", style="dim")
    table.add_column("首条消息")
    for idx, item in enumerate(sessions, 1):
        row = [
            str(idx),
            item["session_id"],
            item["mode"],
            str(item["message_count"]),
            item["updated_at"],
        ]
        if include_all:
            row.append(item["working_dir"])
        row.append(item["preview"])
        table.add_row(*row)
    console.print(table)
    hint = "/resume [编号或会话ID] --all" if include_all else "/resume [编号或会话ID]"
    console.print(f"[dim]使用 {hint} 恢复指定会话（留空恢复最近一条）。[/dim]")


async def run_interactive(
    config: Config,
    *,
    auto_approve: bool | None = None,
    working_dir: Path | None = None,
    max_turns: int | None = None,
    no_color: bool = False,
):
    """运行交互式命令行会话。"""
    stats.reset_session_stats()
    working_dir = working_dir or (Path(config.working_directory) if config.working_directory else Path.cwd())
    session = _create_session(config, working_dir, auto_approve, max_turns=max_turns, interactive=None)

    ui.print_banner()
    ui.print_welcome(
        working_dir,
        session.mode_label,
        session.available_roles,
        session.loaded_instruction_files,
    )

    use_enhanced_prompt = (
        is_prompt_toolkit_available()
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and not _is_prompt_ask_patched()
    )
    prompt_session = (
        create_prompt_session(working_dir, config, no_color=no_color)
        if use_enhanced_prompt
        else None
    )

    try:
        while True:
            try:
                console.print()
                if prompt_session is not None:
                    raw_input = await prompt_session.prompt_async(
                        build_prompt_message(
                            session.mode_label,
                            session.auto_approve,
                            session.plan_mode,
                            no_color=no_color,
                        )
                    )
                    user_input = raw_input.strip()
                else:
                    tag_parts = [session.mode_label]
                    if session.plan_mode:
                        tag_parts.append("规划")
                    if session.auto_approve:
                        tag_parts.append("自动确认")
                    tag = f"[{' | '.join(tag_parts)}]"
                    user_input = Prompt.ask(f"[cyan]{tag}[/cyan] [bold green]>[/bold green]").strip()

                if not user_input:
                    continue

                if user_input.startswith("/"):
                    parts = user_input.split(maxsplit=1)
                    command = parts[0].lower()

                    if command in ("/exit", "/quit", "/q"):
                        ui.print_goodbye()
                        break
                    elif command == "/new":
                        await session.aclose()
                        if get_config_path().exists():
                            fresh_config, cfg_err = load_config_with_error()
                            if cfg_err:
                                console.print(f"{cfg_err}，将继续使用当前配置。", style="yellow", markup=False)
                            elif fresh_config.get_configured_roles():
                                config = fresh_config
                        stats.reset_session_stats()
                        session = _create_session(
                            config, working_dir, auto_approve, max_turns=max_turns, interactive=None
                        )
                        if use_enhanced_prompt:
                            prompt_session = create_prompt_session(working_dir, config, no_color=no_color)
                        console.print("[green]已原地开启新会话。[/green]")
                        ui.print_welcome(
                            working_dir,
                            session.mode_label,
                            session.available_roles,
                            session.loaded_instruction_files,
                        )
                    elif command == "/help":
                        print_help()
                    elif command == "/roles":
                        print_roles(config)
                    elif command == "/config":
                        show_config(
                            config,
                            auto_approve=session.auto_approve,
                            working_dir=working_dir,
                            max_turns=max_turns,
                        )
                    elif command == "/clear":
                        session.clear_history()
                        console.print("[green]对话已清空[/green]")
                    elif command == "/context":
                        show_context(working_dir)
                    elif command == "/diff":
                        show_latest_diff(session)
                    elif command == "/undo":
                        steps = 1
                        force = False
                        invalid = False
                        steps_set = False
                        if len(parts) > 1:
                            for tok in parts[1].split():
                                if tok in ("--force", "-f"):
                                    force = True
                                elif not steps_set:
                                    try:
                                        steps = max(1, int(tok))
                                        steps_set = True
                                    except ValueError:
                                        invalid = True
                                        break
                                else:
                                    invalid = True
                                    break
                        if invalid:
                            console.print(
                                "[yellow]用法: /undo [步数] [--force]，例如 /undo 1 或 /undo --force[/yellow]"
                            )
                            continue
                        ok, logs = session.coordinator.tool_registry.checkpoints.undo(
                            steps, force=force
                        )
                        style = "green" if ok else "yellow"
                        console.print("\n".join(logs), style=style, markup=False)
                    elif command == "/sessions":
                        arg_tokens = parts[1].split() if len(parts) > 1 else []
                        if any(tok not in ("--all", "-a") for tok in arg_tokens):
                            console.print("[yellow]用法: /sessions [--all][/yellow]")
                            continue
                        show_saved_sessions(working_dir, include_all=bool(arg_tokens))
                    elif command == "/resume":
                        include_all = False
                        refs: list[str] = []
                        if len(parts) > 1:
                            for tok in parts[1].split():
                                if tok in ("--all", "-a"):
                                    include_all = True
                                else:
                                    refs.append(tok)
                        if len(refs) > 1:
                            console.print("[yellow]用法: /resume [编号或会话ID] [--all][/yellow]")
                            continue
                        ref = refs[0] if refs else ""
                        ok, msg = session.load_from_store(ref, include_all=include_all)
                        style = "green" if ok else "yellow"
                        console.print(msg, style=style, markup=False)
                    elif command == "/model":
                        parts = user_input.split()
                        if len(parts) == 1:
                            show_models(config)
                        elif len(parts) >= 2 and parts[1] == "list":
                            show_models(config)
                        elif len(parts) == 4 and parts[1] == "use":
                            role_name = parts[2].lower()
                            model_name = parts[3]

                            valid_roles = [r.value for r in ModelRole]
                            if role_name not in valid_roles:
                                console.print(f"[red]无效角色：{role_name}。可选角色：{', '.join(valid_roles)}[/red]")
                                continue

                            if model_name not in config.models:
                                console.print(f"[red]配置中未找到模型 '{model_name}'。[/red]")
                                continue

                            # 更新角色绑定的模型并保存到配置文件
                            config.role_configs[role_name].use_model = model_name
                            save_config(config)

                            console.print(f"[green]角色 '{role_name}' 已切换为模型 '{model_name}'。[/green]")

                            # 就地重建模型客户端，保留当前模式、历史和自动确认状态，并同步单价
                            session.coordinator.reload_agents()
                            stats.configure_pricing(config.get_all_role_pricing())
                        else:
                            console.print("[yellow]用法: /model list 或 /model use <role> <model_name>[/yellow]")
                    elif command == "/key":
                        key_parts = user_input.split()
                        if len(key_parts) == 1 or (len(key_parts) == 2 and key_parts[1].lower() == "status"):
                            show_credentials_status(config)
                        elif len(key_parts) == 3 and key_parts[1].lower() == "set":
                            model_name = key_parts[2]
                            if model_name not in config.models:
                                console.print(f"[red]配置中未找到模型 '{model_name}'。[/red]")
                                continue
                            try:
                                secret = getpass.getpass("请输入 API 密钥（输入时不回显）: ").strip()
                            except (EOFError, KeyboardInterrupt):
                                console.print("[dim]已取消设置。[/dim]")
                                continue
                            if not secret:
                                console.print("[yellow]API 密钥为空，未更改。[/yellow]")
                                continue
                            try:
                                ref = credential_store.set_secret(model_name, secret)
                            except (RuntimeError, ValueError, OSError) as exc:
                                console.print(f"保存凭据失败：{exc}", style="red", markup=False)
                                continue
                            config.models[model_name].api_key_ref = ref
                            save_config(config)
                            session.coordinator.reload_agents()
                            sec = config.get_model_secret_info(model_name)
                            console.print(
                                f"[green]已加密保存模型 '{model_name}' 的 API 密钥（{sec['ref']} · {sec['hint']}）。[/green]"
                            )
                        elif len(key_parts) == 3 and key_parts[1].lower() == "delete":
                            model_name = key_parts[2]
                            if model_name not in config.models:
                                console.print(f"[red]配置中未找到模型 '{model_name}'。[/red]")
                                continue
                            old_ref = config.models[model_name].api_key_ref
                            credential_store.delete_secret(old_ref)
                            config.models[model_name].api_key_ref = None
                            save_config(config)
                            session.coordinator.reload_agents()
                            console.print(f"[green]已清除模型 '{model_name}' 的凭据引用。[/green]")
                        else:
                            console.print("[yellow]用法: /key status | /key set <model_name> | /key delete <model_name>[/yellow]")
                    elif command == "/yes":
                        session.auto_approve = not session.auto_approve
                        msg = "自动确认模式已启用" if session.auto_approve else "自动确认模式已禁用"
                        console.print(f"[green]{msg}[/green]")
                    elif command == "/status":
                        status = session.get_collaboration_status()
                        if status.get("status") != "unavailable":
                            phase = status.get("phase", "未知")
                            memory = status.get("memory", {})
                            agents_info = "\n".join(
                                f"  - {a['role']} ({a['model']})" for a in status.get("agents", [])
                            )

                            memory_info = ""
                            if memory:
                                memory_info = f"\n\n记忆：{memory.get('message_count', 0)} 条消息，~{memory.get('total_tokens', 0)} tokens"

                            console.print(Panel(
                                Text(
                                    f"阶段: {phase}\n\n"
                                    f"代理:\n{agents_info}"
                                    f"{memory_info}"
                                ),
                                title=Text("协作状态", style="bold cyan"),
                                title_align="left",
                                border_style="cyan",
                                box=ROUNDED,
                                padding=(0, 1),
                            ))
                        else:
                            console.print("[yellow]协作系统未激活[/yellow]")
                    elif command == "/memory":
                        session.show_memory_stats()
                    elif command in ["/fast", "/pro", "/sonnet", "/opus", "/parallel", "/leader", "/auto"]:
                        mode = command[1:]

                        # 解析模式参数
                        leader_role = None
                        if len(parts) > 1:
                            args = parts[1].split()
                            if "-y" in args or "--yes" in args:
                                session.auto_approve = True
                                console.print("[dim]自动确认模式已启用[/dim]")

                            # 提取 /leader 指定的角色名
                            if command == "/leader":
                                for arg in args:
                                    if not arg.startswith("-"):
                                        leader_role = arg
                                        break

                        session.set_mode(mode, leader_role=leader_role)
                    elif command == "/stats":
                        console.print(Panel(
                            Text(stats.get_combined_summary()),
                            title=Text("API 调用统计", style="bold cyan"),
                            title_align="left",
                            border_style="cyan",
                            box=ROUNDED,
                            padding=(0, 1),
                        ))
                    elif command == "/compact":
                        focus = parts[1].strip() if len(parts) > 1 else ""
                        ok, msg = await session.compact_conversation(focus)
                        console.print(msg, style="green" if ok else "yellow", markup=False)
                    elif command == "/plan":
                        plan_req = parts[1].strip() if len(parts) > 1 else ""
                        if not plan_req:
                            session.plan_mode = not session.plan_mode
                            state_msg = (
                                "已进入只读规划模式（仅开放本地只读工具，再次输入 /plan 退出）"
                                if session.plan_mode
                                else "已退出只读规划模式，恢复执行工具"
                            )
                            console.print(f"[green]{state_msg}[/green]")
                        else:
                            stats.reset_stats()
                            session.coordinator.tool_registry.begin_turn(plan_req[:60])
                            ui.print_turn_header("只读规划模式 (/plan)")
                            feedback = ""
                            prev_plan = ""
                            while True:
                                plan_text = await session.generate_plan(
                                    plan_req,
                                    revision_feedback=feedback,
                                    previous_plan=prev_plan,
                                )
                                console.print()
                                console.print(Markdown(plan_text))
                                choice, feedback = await ui.confirm_plan_execution(plan_text)
                                if choice == "execute":
                                    session.plan_mode = False
                                    exec_prompt = (
                                        f"{plan_req}\n\n"
                                        f"请严格按以下已批准方案执行并完成验证：\n{plan_text}"
                                    )
                                    await session.process_message(exec_prompt)
                                    session.save_to_store()
                                    break
                                if choice == "revise":
                                    prev_plan = plan_text
                                    continue
                                console.print("[dim]已取消执行该方案。[/dim]")
                                break
                    else:
                        console.print(f"[red]未知命令: {command}[/red]")
                        console.print("[dim]输入 /help 查看可用命令[/dim]")
                else:
                    try:
                        await session.process_message(user_input)
                        session.save_to_store()
                    except asyncio.CancelledError:
                        task = asyncio.current_task()
                        if task is not None and hasattr(task, "uncancel"):
                            while task.cancelling():
                                task.uncancel()
                        console.print("\n[yellow]操作已取消[/yellow]")
                    except Exception as e:
                        console.print(f"错误：{e}", style="red", markup=False)

            except KeyboardInterrupt:
                console.print("\n[cyan]使用 /exit 退出[/cyan]")
            except EOFError:
                break
    finally:
        await session.aclose()


def _wants_json_output(argv: list[str]) -> bool:
    """在 argparse 解析失败前预判调用方是否请求了 JSON 输出格式。"""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            break
        if arg == "--output-format=json":
            return True
        if arg == "--output-format" and i + 1 < len(argv) and argv[i + 1] == "json":
            return True
        i += 1
    return False


def _write_json_stdout(payload: dict) -> None:
    """向 stdout 输出单行 UTF-8 JSON，避免 Windows GBK 流乱码或编码异常。"""
    text = json.dumps(payload, ensure_ascii=False) + "\n"
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None and hasattr(buffer, "write"):
        try:
            sys.stdout.flush()
            buffer.write(text.encode("utf-8"))
            buffer.flush()
            return
        except (OSError, ValueError, TypeError):
            pass
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except UnicodeEncodeError:
        sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
        sys.stdout.flush()


class _HydraArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, json_errors: bool = False, **kwargs):
        self._json_errors = json_errors
        super().__init__(*args, **kwargs)

    def error(self, message: str):
        if self._json_errors:
            _emit_json_error(f"参数错误：{message}")
            self.exit(2)
        super().error(message)


def _emit_json_error(
    error: str,
    *,
    mode: str = "none",
    started_at: float | None = None,
    session: ChatSession | None = None,
) -> None:
    """在 JSON 模式下向 stdout 输出统一格式的单条错误载荷。"""
    elapsed = round(time.time() - started_at, 3) if started_at is not None else 0.0
    payload = {
        "ok": False,
        "mode": session.mode_label if session is not None else mode,
        "response": session.last_response if session is not None else "",
        "error": error,
        "elapsed_seconds": elapsed,
        "stats": stats.get_session_stats().to_dict(),
        "files_created": list(session.work_history.files_created) if session is not None else [],
        "files_modified": list(session.work_history.files_modified) if session is not None else [],
        "files_deleted": list(session.work_history.files_deleted) if session is not None else [],
    }
    _write_json_stdout(payload)


async def _run_once(
    config: Config,
    working_dir: Path,
    auto_approve: bool | None,
    prompt: str,
    *,
    max_turns: int | None = None,
    output_format: str = "text",
) -> int:
    """执行单次非交互请求并在出错时返回非零退出码；支持 JSON 结构化输出。"""
    stats.reset_session_stats()
    started_at = time.time()
    is_json = output_format == "json"
    prev_quiet = console.quiet
    session: ChatSession | None = None
    try:
        if is_json:
            console.quiet = True
            with redirect_stdout(StringIO()):
                session = _create_session(
                    config, working_dir, auto_approve, max_turns=max_turns, interactive=False
                )
                await session.process_message(prompt)
        else:
            session = _create_session(
                config, working_dir, auto_approve, max_turns=max_turns, interactive=False
            )
            await session.process_message(prompt)
        session.save_to_store()
        if is_json:
            console.quiet = prev_quiet
            ok = session.last_error is None
            payload = {
                "ok": ok,
                "mode": session.mode_label,
                "response": session.last_response,
                "error": session.last_error,
                "elapsed_seconds": round(time.time() - started_at, 3),
                "stats": stats.get_session_stats().to_dict(),
                "files_created": list(session.work_history.files_created),
                "files_modified": list(session.work_history.files_modified),
                "files_deleted": list(session.work_history.files_deleted),
            }
            _write_json_stdout(payload)
            return 0 if ok else 1
        return 0 if session.last_error is None else 1
    except Exception as e:
        if is_json:
            console.quiet = prev_quiet
            _emit_json_error(str(e), started_at=started_at, session=session)
        else:
            console.print(f"错误：{e}", style="red", markup=False)
        return 1
    finally:
        console.quiet = prev_quiet
        if session is not None:
            await session.aclose()


def _run_web_cli(argv: list[str]) -> None:
    """解析 `hydra web` 子命令参数并启动本地工作台。"""
    parser = argparse.ArgumentParser(
        prog="hydra web",
        description="启动 Hydra Code 本地可视化工作台（仅限本机回环地址访问）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听的回环地址（默认 127.0.0.1）")
    parser.add_argument("--port", "-p", type=int, default=0, help="监听端口（0 表示自动分配空闲端口）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--directory", "-d", type=str, help="初始工作目录")
    parser.add_argument("--yes", "-y", action="store_true", default=None, help="本次工作台默认开启自动确认")
    web_args = parser.parse_args(argv)

    from .web.server import run_web_server

    working_dir = Path(web_args.directory) if web_args.directory else Path.cwd()
    try:
        run_web_server(
            host=web_args.host,
            port=web_args.port,
            open_browser=not web_args.no_browser,
            working_dir=working_dir,
            auto_approve=web_args.yes,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        sys.exit(2)


def main():
    """CLI 命令行参数解析与程序启动入口。"""
    if len(sys.argv) >= 2 and sys.argv[1] == "web":
        _run_web_cli(sys.argv[2:])
        return

    parser = _HydraArgumentParser(
        description="Hydra Code - 动态多模型 AI 编程助手",
        epilog="子命令：hydra web [--host 127.0.0.1] [--port 0] [--no-browser] [-d DIR]  启动本地可视化工作台",
        json_errors=_wants_json_output(sys.argv[1:]),
    )
    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=f"hydra-code {__version__}",
        help="显示当前版本号并退出",
    )
    parser.add_argument(
        "--config",
        "-c",
        action="store_true",
        help="显示当前配置文件默认值",
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="创建示例配置文件",
    )
    parser.add_argument(
        "--directory",
        "-d",
        type=str,
        help="本次会话的工作目录",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        default=None,
        help="仅本次会话开启全量自动确认（默认本地只读免确认、常规 [Y/a/n]、高危 [y/N] 拦截）",
    )
    parser.add_argument(
        "--max-turns",
        type=int,
        default=None,
        help="仅本次会话设置最大轮数（0 表示交互不限、非交互默认 50；正整数为硬上限）",
    )
    parser.add_argument(
        "--output-format",
        choices=["text", "json"],
        default="text",
        help="非交互模式输出格式（text 或 json，json 便于自动化评测）",
    )
    parser.add_argument(
        "--roles",
        action="store_true",
        help="列出可用角色配置",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="禁用终端 ANSI 颜色输出（同样支持 NO_COLOR 环境变量）",
    )
    parser.add_argument(
        "prompt",
        nargs="?",
        help="单次执行的提示内容（非交互模式）",
    )

    args = parser.parse_args()
    no_color = bool(args.no_color) or bool(os.environ.get("NO_COLOR", ""))
    configure_console(no_color=no_color)
    is_json = args.output_format == "json"

    if args.max_turns is not None and args.max_turns < 0:
        err = "--max-turns 不能为负数（0 表示交互不限、非交互默认 50）。"
        if is_json:
            _emit_json_error(err)
        else:
            console.print(f"[red]{err}[/red]")
        sys.exit(2)

    if args.init:
        create_sample_config()
        console.print(f"[green]已创建示例配置文件 {get_config_path()}[/green]")
        console.print("[dim]请编辑文件并添加您的 API 密钥[/dim]")
        return

    config, config_err = load_config_with_error()
    if config_err:
        if is_json:
            _emit_json_error(config_err)
            sys.exit(1)
        console.print(f"{config_err}，将使用默认配置。", style="yellow", markup=False)

    if args.config:
        show_config(config)
        return

    if args.roles:
        print_roles(config)
        return

    configured_roles = config.get_configured_roles()
    if not configured_roles:
        msg = "没有配置任何 API 密钥，请先运行 'hydra --init' 创建配置文件。"
        if is_json:
            _emit_json_error(msg)
        else:
            console.print("[red]没有配置任何 API 密钥[/red]")
            console.print("[dim]运行 'hydra --init' 创建配置文件[/dim]")
        sys.exit(1)

    if args.yes and not is_json:
        console.print("[dim]自动确认模式已启用[/dim]")

    dir_str = args.directory or config.working_directory
    working_dir = Path(dir_str) if dir_str else Path.cwd()

    # 支持非交互管道输入（如 git diff | hydra "审查改动"）
    stdin_text = ""
    if not sys.stdin.isatty() and not _is_prompt_ask_patched():
        try:
            stdin_text = sys.stdin.read().strip()
        except OSError:
            stdin_text = ""

    prompt = args.prompt or ""
    if stdin_text:
        prompt = f"{prompt}\n\n---\n{stdin_text}" if prompt else stdin_text

    if prompt:
        if is_json:
            exit_code = asyncio.run(
                _run_once(config, working_dir, args.yes, prompt, max_turns=args.max_turns, output_format="json")
            )
        else:
            exit_code = asyncio.run(_run_once(config, working_dir, args.yes, prompt, max_turns=args.max_turns))
        if exit_code != 0:
            sys.exit(exit_code)
    else:
        if is_json:
            _emit_json_error("--output-format json 仅支持非交互模式（请提供 prompt 或管道输入）。")
            sys.exit(2)
        asyncio.run(
            run_interactive(
                config,
                auto_approve=args.yes,
                working_dir=working_dir,
                max_turns=args.max_turns,
                no_color=no_color,
            )
        )


if __name__ == "__main__":
    main()
