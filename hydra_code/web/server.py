"""Hydra Code 本地可视化工作台 FastAPI 服务与四道安全护栏。"""

import asyncio
import copy
import hmac
import json
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__, session_store, stats
from ..chat import ChatSession
from ..clients import Message, Role, create_client
from ..config import (
    SUPPORTED_PROVIDERS,
    VALID_ROLES,
    Config,
    ModelProfile,
    load_config_with_error,
    get_config_path,
    save_config,
)
from ..reasoning import (
    STANDARD_REASONING_LEVELS,
    get_reasoning_presets_meta,
    infer_reasoning_preset,
    normalize_reasoning_effort,
    normalize_reasoning_preset,
    parse_reasoning_values_map,
    validate_reasoning_field,
)
from ..credentials import _sanitize_key_id, credential_store, is_valid_secret_ref, mask_secret
from ..input_handler import _collect_workspace_files
from ..orchestration import ModelRole
from ..security import (
    build_isolated_python_env,
    get_trusted_subprocess_cwd,
    resolve_trusted_executable,
    validate_provider_base_url,
)
from ..ui import use_ui
from .ui_adapter import WebUIAdapter

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
STATIC_DIR = Path(__file__).resolve().parent / "static"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_MODEL_NAME_BAD_CHARS = ("/", "\\", "\x00")
_TK_PICK_DIR_SCRIPT = r"""
import ctypes
import sys
import tkinter as tk
from tkinter import filedialog

initial_dir = sys.argv[1] if len(sys.argv) > 1 else ""
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

root = tk.Tk()
root.withdraw()
try:
    root.attributes("-topmost", True)
except Exception:
    pass
root.update()
selected = filedialog.askdirectory(
    parent=root,
    initialdir=initial_dir or None,
    title="选择 Hydra Code 工作目录",
    mustexist=True,
)
root.destroy()
if selected:
    sys.stdout.buffer.write(selected.encode("utf-8"))
"""


def _run_dir_dialog_sync(initial_dir: str) -> tuple[str, str]:
    """在独立隔离的子进程中打开系统文件夹选择器，规避 Tcl 线程限制与工作区模块劫持。"""
    trusted_cwd = get_trusted_subprocess_cwd()
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "timeout": 300,
        "cwd": trusted_cwd,
        "env": build_isolated_python_env(),
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def _parse_proc(proc: subprocess.CompletedProcess[bytes]) -> Optional[tuple[str, str]]:
        if proc.returncode != 0:
            return None
        chosen = proc.stdout.decode("utf-8", errors="replace").strip()
        if not chosen:
            return ("cancelled", "")
        return ("ok", chosen)

    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _TK_PICK_DIR_SCRIPT, initial_dir],
            **kwargs,
        )
        parsed = _parse_proc(proc)
        if parsed is not None:
            return parsed
    except subprocess.TimeoutExpired:
        return ("cancelled", "")
    except OSError:
        pass

    extra_untrusted = (initial_dir,) if initial_dir else ()
    fallbacks: list[list[str]] = []
    if sys.platform == "darwin":
        osascript_bin = resolve_trusted_executable("osascript", extra_untrusted_dirs=extra_untrusted)
        if osascript_bin is not None:
            fallbacks.append([
                str(osascript_bin), "-e",
                'POSIX path of (choose folder with prompt "选择 Hydra Code 工作目录")',
            ])
    elif sys.platform != "win32":
        zenity_bin = resolve_trusted_executable("zenity", extra_untrusted_dirs=extra_untrusted)
        if zenity_bin is not None:
            cmd = [str(zenity_bin), "--file-selection", "--directory", "--title=选择 Hydra Code 工作目录"]
            if initial_dir:
                cmd.append(f"--filename={initial_dir.rstrip('/')}/")
            fallbacks.append(cmd)
        kdialog_bin = resolve_trusted_executable("kdialog", extra_untrusted_dirs=extra_untrusted)
        if kdialog_bin is not None:
            fallbacks.append([
                str(kdialog_bin), "--getexistingdirectory", initial_dir or ".",
                "--title", "选择 Hydra Code 工作目录",
            ])

    for cmd in fallbacks:
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=300, cwd=trusted_cwd)
            if proc.returncode == 0:
                chosen = proc.stdout.decode("utf-8", errors="replace").strip()
                return ("ok", chosen) if chosen else ("cancelled", "")
            # zenity/kdialog/osascript 在用户点击取消时返回退出码 1
            stderr_text = proc.stderr.decode("utf-8", errors="replace").lower()
            if proc.returncode == 1 and "display" not in stderr_text and "can't open" not in stderr_text:
                return ("cancelled", "")
        except subprocess.TimeoutExpired:
            return ("cancelled", "")
        except OSError:
            continue

    return ("unsupported", "当前环境不支持打开系统文件夹选择器，请手动输入路径。")


async def _pick_directory_dialog(initial_dir: str) -> tuple[str, str]:
    return await asyncio.to_thread(_run_dir_dialog_sync, initial_dir)


def validate_bind_host(host: str) -> str:
    """严格限定仅监听本机回环地址，禁止暴露至局域网或公网。"""
    normalized = (host or "").strip().lower()
    if normalized not in LOOPBACK_HOSTS:
        raise ValueError("hydra web 仅允许绑定本机回环地址（127.0.0.1 / localhost / ::1）。")
    return normalized


def _parse_host_header(raw: str) -> Optional[tuple[str, Optional[int]]]:
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return None
        host = text[1:end].lower()
        rest = text[end + 1:]
        if not rest:
            return host, None
        if not rest.startswith(":") or not rest[1:].isdigit():
            return None
        port = int(rest[1:])
        return (host, port) if 1 <= port <= 65535 else None
    if ":" in text:
        host_part, port_part = text.rsplit(":", 1)
        if not host_part or ":" in host_part or not port_part.isdigit():
            return None
        port = int(port_part)
        return (host_part.lower(), port) if 1 <= port <= 65535 else None
    return text.lower(), None


def _parse_origin_like(raw: str) -> Optional[tuple[str, int]]:
    text = (raw or "").strip()
    if not text or text.lower() == "null":
        return None
    parsed = urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return parsed.hostname.lower(), port


def _check_host_and_origin(
    headers: Any,
    *,
    method: str,
    is_websocket: bool = False,
    scheme: str = "http",
) -> Optional[str]:
    host_info = _parse_host_header(headers.get("host", ""))
    if host_info is None or host_info[0] not in LOOPBACK_HOSTS:
        return "非法的 Host 请求头，已拒绝访问。"

    sec_fetch_site = (headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
        return "检测到跨站请求来源，已拒绝访问。"

    if is_websocket or method.upper() not in _SAFE_METHODS:
        host_name, host_port = host_info
        effective_port = host_port if host_port is not None else (
            443 if str(scheme or "").lower() in ("https", "wss") else 80
        )
        origin_raw = headers.get("origin")
        if origin_raw is not None:
            origin_info = _parse_origin_like(origin_raw)
            if origin_info is None or origin_info[0] not in LOOPBACK_HOSTS:
                return "非法的 Origin 请求头，已拒绝访问。"
            if origin_info != (host_name, effective_port):
                return "Origin 与目标 Host 不匹配，已拒绝访问。"
        else:
            referer_raw = headers.get("referer")
            if referer_raw is not None:
                ref_info = _parse_origin_like(referer_raw)
                if ref_info is None or ref_info[0] not in LOOPBACK_HOSTS:
                    return "非法的 Referer 请求头，已拒绝访问。"
                if ref_info != (host_name, effective_port):
                    return "Referer 与目标 Host 不匹配，已拒绝访问。"
    return None


def _redact_secret(text: str, secret: Optional[str]) -> str:
    if not text or not secret:
        return text
    cleaned = secret.strip()
    if len(cleaned) < 4:
        return text
    return text.replace(cleaned, mask_secret(cleaned))


def _read_git_branch(working_dir: Path) -> str:
    current = working_dir.resolve()
    for candidate in (current, *current.parents):
        dot_git = candidate / ".git"
        if not dot_git.exists():
            continue
        git_dir = dot_git
        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                return ""
            if content.lower().startswith("gitdir:"):
                raw_target = content.split(":", 1)[1].strip()
                target = Path(raw_target)
                git_dir = target if target.is_absolute() else (candidate / target)
            else:
                return ""
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return ""
        try:
            head = head_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return ""
        if head.startswith("ref: "):
            ref = head[5:].strip()
            return ref.removeprefix("refs/heads/")
        return head[:7] if head else ""
    return ""


def _serialize_work_history(work_history: Any) -> dict[str, list[str]]:
    return {
        "files_created": list(getattr(work_history, "files_created", [])),
        "files_modified": list(getattr(work_history, "files_modified", [])),
        "files_deleted": list(getattr(work_history, "files_deleted", [])),
        "commands_run": list(getattr(work_history, "commands_run", [])),
    }


def _placeholder_html() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hydra Code 工作台</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; margin: 48px auto; max-width: 640px; padding: 0 20px; line-height: 1.6; color: #1f2937; }
  code { background: #f3f4f6; padding: 2px 6px; border-radius: 4px; }
</style>
</head>
<body>
  <h1>Hydra Code 本地工作台后端已就绪</h1>
  <p>静态前端资源尚未部署到 <code>hydra_code/web/static/index.html</code>，当前 API 与 WebSocket 服务可正常运行。</p>
</body>
</html>"""


@dataclass
class _SessionRecord:
    created_at: float
    last_seen: float
    expires_at: float


@dataclass
class _WsTicket:
    session_token: str
    expires_at: float


class WebAuthManager:
    """管理一次性引导令牌、同源 Bearer 会话与短寿命一次性 WebSocket 票据。"""

    def __init__(
        self,
        bootstrap_token: Optional[str] = None,
        *,
        session_idle_ttl: float = 12 * 3600.0,
        session_max_ttl: float = 24 * 3600.0,
        ws_ticket_ttl: float = 30.0,
    ):
        self._bootstrap_token: Optional[str] = bootstrap_token or secrets.token_urlsafe(32)
        self._session_idle_ttl = max(1.0, float(session_idle_ttl))
        self._session_max_ttl = max(1.0, float(session_max_ttl))
        self._ws_ticket_ttl = max(1.0, float(ws_ticket_ttl))
        self._sessions: dict[str, _SessionRecord] = {}
        self._ws_tickets: dict[str, _WsTicket] = {}

    @property
    def bootstrap_token(self) -> Optional[str]:
        return self._bootstrap_token

    def _prune_expired(self, now: float) -> None:
        expired_sessions = [
            sid
            for sid, rec in self._sessions.items()
            if now >= rec.expires_at or (now - rec.last_seen) >= self._session_idle_ttl
        ]
        for sid in expired_sessions:
            self._sessions.pop(sid, None)
        expired_tickets = [
            t
            for t, info in self._ws_tickets.items()
            if now >= info.expires_at or info.session_token not in self._sessions
        ]
        for t in expired_tickets:
            self._ws_tickets.pop(t, None)

    def redeem_bootstrap_token(self, token: str) -> Optional[tuple[str, int]]:
        if not self._bootstrap_token or not token:
            return None
        if not hmac.compare_digest(self._bootstrap_token, token):
            return None
        self._bootstrap_token = None
        now = time.monotonic()
        self._prune_expired(now)
        session_token = secrets.token_urlsafe(32)
        self._sessions[session_token] = _SessionRecord(
            created_at=now,
            last_seen=now,
            expires_at=now + self._session_max_ttl,
        )
        return session_token, int(self._session_max_ttl)

    def _find_session_key(self, token: Optional[str], now: float) -> Optional[str]:
        if not token:
            return None
        self._prune_expired(now)
        matched: Optional[str] = None
        for sid in self._sessions:
            if hmac.compare_digest(sid, token):
                matched = sid
        return matched

    def validate_session(self, token: Optional[str]) -> bool:
        now = time.monotonic()
        matched = self._find_session_key(token, now)
        if matched is None:
            return False
        self._sessions[matched].last_seen = now
        return True

    def revoke_session(self, token: Optional[str]) -> bool:
        now = time.monotonic()
        matched = self._find_session_key(token, now)
        if matched is None:
            return False
        self._sessions.pop(matched, None)
        for t in [k for k, info in self._ws_tickets.items() if info.session_token == matched]:
            self._ws_tickets.pop(t, None)
        return True

    def revoke_all_sessions(self) -> None:
        self._sessions.clear()
        self._ws_tickets.clear()

    def issue_ws_ticket(self, session_token: str) -> Optional[tuple[str, int]]:
        now = time.monotonic()
        matched = self._find_session_key(session_token, now)
        if matched is None:
            return None
        self._sessions[matched].last_seen = now
        ticket = secrets.token_urlsafe(24)
        self._ws_tickets[ticket] = _WsTicket(
            session_token=matched,
            expires_at=now + self._ws_ticket_ttl,
        )
        return ticket, int(self._ws_ticket_ttl)

    def redeem_ws_ticket(self, ticket: Optional[str]) -> Optional[str]:
        if not ticket:
            return None
        now = time.monotonic()
        self._prune_expired(now)
        matched: Optional[str] = None
        for key in self._ws_tickets:
            if hmac.compare_digest(key, ticket):
                matched = key
        if matched is None:
            return None
        info = self._ws_tickets.pop(matched)
        if info.session_token not in self._sessions:
            return None
        self._sessions[info.session_token].last_seen = now
        return info.session_token


class BootstrapAuthRequest(BaseModel):
    token: str


class ModelCreateRequest(BaseModel):
    name: str
    provider: str = "openai"
    base_url: str
    model_name: str
    api_key: Optional[str] = None
    api_key_ref: Optional[str] = None
    max_tokens: Optional[int] = Field(default=None, gt=0)
    description: Optional[str] = None
    input_price_per_1m: Optional[float] = Field(default=None, ge=0.0)
    output_price_per_1m: Optional[float] = Field(default=None, ge=0.0)
    cached_price_per_1m: Optional[float] = Field(default=None, ge=0.0)
    currency: str = "USD"
    request_timeout: Optional[float] = Field(default=None, gt=0.0)
    context_window: Optional[int] = Field(default=None, gt=0)
    api_version: Optional[str] = None
    reasoning_preset: str = "auto"
    reasoning_effort: Optional[str] = None
    reasoning_field: Optional[str] = None
    reasoning_values: Optional[dict[str, Any]] = None
    allow_insecure_http: bool = False


class ModelUpdateRequest(BaseModel):
    provider: Optional[str] = None
    base_url: Optional[str] = None
    model_name: Optional[str] = None
    api_key: Optional[str] = None
    api_key_ref: Optional[str] = None
    clear_api_key: bool = False
    max_tokens: Optional[int] = Field(default=None, gt=0)
    description: Optional[str] = None
    input_price_per_1m: Optional[float] = Field(default=None, ge=0.0)
    output_price_per_1m: Optional[float] = Field(default=None, ge=0.0)
    cached_price_per_1m: Optional[float] = Field(default=None, ge=0.0)
    currency: Optional[str] = None
    request_timeout: Optional[float] = Field(default=None, gt=0.0)
    context_window: Optional[int] = Field(default=None, gt=0)
    api_version: Optional[str] = None
    reasoning_preset: Optional[str] = None
    reasoning_effort: Optional[str] = None
    reasoning_field: Optional[str] = None
    reasoning_values: Optional[dict[str, Any]] = None
    allow_insecure_http: Optional[bool] = None


class RolesUpdateRequest(BaseModel):
    roles: dict[str, Optional[str]]
    role_reasoning_efforts: Optional[dict[str, Optional[str]]] = None


class SettingsUpdateRequest(BaseModel):
    default_work_mode: Optional[str] = None
    single_model_mode: Optional[bool] = None
    max_tokens: Optional[int] = Field(default=None, gt=0)
    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    auto_approve: Optional[bool] = None
    max_turns: Optional[int] = Field(default=None, ge=0)
    request_timeout: Optional[float] = Field(default=None, gt=0.0)
    auto_compact: Optional[bool] = None
    verify_after_edit: Optional[bool] = None
    default_reasoning_effort: Optional[str] = None


class WorkspaceUpdateRequest(BaseModel):
    working_dir: str


class WorkspaceBrowseRequest(BaseModel):
    apply: bool = True


class ModeUpdateRequest(BaseModel):
    mode: Optional[str] = None
    leader_role: Optional[str] = None
    permission_mode: Optional[str] = None
    plan_mode: Optional[bool] = None
    auto_approve: Optional[bool] = None
    reasoning_effort: Optional[str] = None
    role_reasoning_efforts: Optional[dict[str, Optional[str]]] = None
    reset_reasoning: bool = False


class ResumeRequest(BaseModel):
    include_all: bool = False


class SessionPinRequest(BaseModel):
    pinned: bool = Field(strict=True)


class UndoRequest(BaseModel):
    steps: int = Field(default=1, gt=0)
    force: bool = False


class CompactRequest(BaseModel):
    focus: str = ""


class WorkbenchState:
    """持有本地工作台共享的配置、会话实例、认证与运行任务锁。"""

    def __init__(
        self,
        config: Config,
        working_dir: Path,
        *,
        auto_approve: Optional[bool] = None,
        bootstrap_token: Optional[str] = None,
    ):
        self.config = config
        self.working_dir = working_dir.resolve()
        self.auto_approve_override = auto_approve
        self.auth = WebAuthManager(bootstrap_token=bootstrap_token)
        self.turn_lock = asyncio.Lock()
        self.browse_lock = asyncio.Lock()
        self._browsing = False
        self._ws_adapters: set[WebUIAdapter] = set()
        self._ws_session_tokens: dict[WebUIAdapter, str] = {}
        self._ws_sockets: dict[WebUIAdapter, WebSocket] = {}
        self._logs: deque[dict[str, Any]] = deque(maxlen=500)
        self._log_seq: int = 0
        self.active_adapter: Optional[WebUIAdapter] = None
        self.active_task: Optional[asyncio.Task[Any]] = None
        self.session = self._build_session()
        self.last_non_plan_permission_mode = self.session.permission_mode

    def record_log(self, entry: dict[str, Any]) -> dict[str, Any]:
        self._log_seq += 1
        stored = {"id": self._log_seq, **entry}
        self._logs.append(stored)
        for adapter in list(self._ws_adapters):
            adapter.emit({"type": "log_entry", "entry": stored})
        return stored

    def get_logs(self, limit: int = 500) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit or 500), 500))
        items = list(self._logs)
        return items[-capped:]

    def clear_logs(self) -> None:
        self._logs.clear()
        for adapter in list(self._ws_adapters):
            adapter.emit({"type": "logs_cleared"})

    def _build_session(self) -> ChatSession:
        session = ChatSession(
            config=self.config,
            working_dir=str(self.working_dir),
            interactive=True,
        )
        if self.auto_approve_override is not None:
            session.auto_approve = bool(self.auto_approve_override)
        return session

    def is_running(self) -> bool:
        return self.active_task is not None and not self.active_task.done()

    def reset_session(self) -> None:
        self.session.clear_history()
        self.session.reset_reasoning_overrides()
        self.session.session_id = session_store.generate_session_id()
        self.session.last_error = None
        self.session.last_save_error = None
        self.session.last_response = ""

    def broadcast_sessions_changed(self, session_id: str) -> None:
        for adapter in list(self._ws_adapters):
            adapter.emit({"type": "sessions_changed", "session_id": session_id})

    def broadcast_state(self, *, exclude: Optional[WebUIAdapter] = None) -> None:
        if not self._ws_adapters:
            return
        snapshot = self.get_session_snapshot()
        for adapter in list(self._ws_adapters):
            if adapter is not exclude:
                adapter.emit({"type": "state_update", "state": snapshot})

    def commit_config(self, candidate: Config, *, created_ref: Optional[str] = None) -> None:
        """候选客户端构建或落盘失败时保留完整的旧工作台。"""
        coordinator = self.session.coordinator
        try:
            with coordinator.stage_agents(candidate):
                save_config(candidate)
                self.config = self.session.config = coordinator.config = candidate
        except Exception as exc:
            if created_ref and not self.is_secret_ref_shared(created_ref):
                with suppress(OSError, RuntimeError):
                    credential_store.delete_secret(created_ref)
            detail = _format_storage_error(exc) if isinstance(exc, OSError) else "模型配置无法加载，请检查服务地址及模型参数。"
            raise HTTPException(status_code=400, detail=detail) from exc
        self.session.usage.configure_pricing(candidate.get_all_role_pricing())

    def _serialize_model(self, model: ModelProfile) -> dict[str, Any]:
        profile = self.config.get_model_reasoning_profile(model.name)
        inferred = infer_reasoning_preset(model.provider, model.base_url, model.model_name)
        return {
            "name": model.name,
            "provider": model.provider,
            "base_url": model.base_url or "",
            "model_name": model.model_name or "",
            "max_tokens": model.max_tokens,
            "description": model.description or "",
            "input_price_per_1m": model.input_price_per_1m,
            "output_price_per_1m": model.output_price_per_1m,
            "cached_price_per_1m": model.cached_price_per_1m,
            "currency": model.currency or "USD",
            "request_timeout": model.request_timeout,
            "context_window": model.context_window,
            "api_version": model.api_version or "",
            "reasoning_preset": profile.preset,
            "reasoning_effort": profile.default_effort,
            "reasoning_field": profile.field or "",
            "reasoning_values": dict(profile.values),
            "inferred_preset": inferred,
            "custom_levels": profile.custom_level_names(),
            "allow_insecure_http": bool(model.allow_insecure_http),
            "secret": self.config.get_model_secret_info(model.name),
        }

    def serialize_config(self) -> dict[str, Any]:
        roles_payload: dict[str, dict[str, Any]] = {}
        for role in VALID_ROLES:
            cfg = self.config.role_configs[role]
            _, base_url, model_name, provider, max_tokens = self.config.get_role_config(role)
            rstate = self.config.resolve_role_reasoning_state(role)
            roles_payload[role] = {
                "role": role,
                "use_model": cfg.use_model or "",
                "configured": self.config.has_role_configured(role),
                "provider": provider or cfg.provider,
                "base_url": base_url or "",
                "model_name": model_name or "",
                "max_tokens": max_tokens,
                "request_timeout": self.config.get_role_timeout(role),
                "context_window": self.config.get_role_context_window(role),
                "reasoning_effort": cfg.reasoning_effort,
                "effective_preset": rstate["effective_preset"],
                "supported": rstate["supported"],
                "model_reasoning_effort": rstate["model_default"],
                "custom_levels": rstate["custom_levels"],
                "secret": self.config.get_role_secret_info(role),
            }
        return {
            "config_path": str(get_config_path()),
            "credential_backend": credential_store.get_backend_info(),
            "supported_providers": list(SUPPORTED_PROVIDERS),
            "valid_roles": list(VALID_ROLES),
            "reasoning_presets": get_reasoning_presets_meta(),
            "reasoning_levels": list(STANDARD_REASONING_LEVELS),
            "models": [self._serialize_model(m) for m in self.config.models.values()],
            "roles": roles_payload,
            "settings": {
                "default_work_mode": self.config.default_work_mode,
                "single_model_mode": self.config.single_model_mode,
                "max_tokens": self.config.max_tokens,
                "temperature": self.config.temperature,
                "auto_approve": self.config.auto_approve,
                "max_turns": self.config.max_turns,
                "request_timeout": self.config.request_timeout,
                "auto_compact": self.config.auto_compact,
                "verify_after_edit": self.config.verify_after_edit,
                "default_reasoning_effort": self.config.default_reasoning_effort,
            },
        }

    def get_session_key(self) -> str:
        non_sys = [m for m in self.session.messages if m.role != Role.SYSTEM]
        last_len = len(str(non_sys[-1].content or "")) if non_sys else 0
        total_len = sum(len(str(m.content or "")) for m in non_sys)
        return f"{self.session.session_id}:{len(non_sys)}:{last_len}:{total_len}"

    def get_session_snapshot(self) -> dict[str, Any]:
        non_sys = [m for m in self.session.messages if m.role != Role.SYSTEM]
        return {
            "session_id": self.session.session_id,
            "session_key": self.get_session_key(),
            "working_dir": str(self.working_dir),
            "git_branch": _read_git_branch(self.working_dir),
            "instruction_files": list(self.session.loaded_instruction_files),
            "mode": self.session.mode,
            "mode_label": self.session.mode_label,
            "leader_role": self.session.leader_role.value,
            "permission_mode": self.session.permission_mode,
            "plan_mode": self.session.plan_mode,
            "auto_approve": self.session.auto_approve,
            "reasoning": self.session.get_reasoning_state(),
            "available_roles": list(self.session.available_roles),
            "checkpoint_count": self.session.coordinator.tool_registry.checkpoints.checkpoint_count,
            "running": self.is_running(),
            "last_error": self.session.last_error,
            "messages": [session_store.serialize_message(m) for m in non_sys],
            "stats": self.session.usage.session_dict(),
            "turn_stats": self.session.usage.turn_dict(),
            "memory": self.session.memory.get_stats(),
            "work_history": _serialize_work_history(self.session.work_history),
        }

    def is_secret_ref_shared(self, ref: Optional[str]) -> bool:
        if not ref:
            return False
        target = ref.strip()
        for model in self.config.models.values():
            if (model.api_key_ref or "").strip() == target:
                return True
        for role_cfg in self.config.role_configs.values():
            if not role_cfg.use_model and (role_cfg.api_key_ref or "").strip() == target:
                return True
        return False

    def stage_model_secret(self, name: str, value: str) -> str:
        """配置提交前使用独立的存储位置，保留旧配置仍引用的凭据。"""
        key_id = _sanitize_key_id(name)
        if not key_id or any(
            self.is_secret_ref_shared(f"{backend}:{key_id}") for backend in ("dpapi", "keyring")
        ):
            key_id = f"{key_id or 'model'}-{secrets.token_hex(8)}"
        try:
            return credential_store.set_secret(key_id, value)
        except OSError as exc:
            raise HTTPException(status_code=400, detail=_format_storage_error(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def switch_workspace(self, new_dir: str) -> None:
        raw = (new_dir or "").strip()
        if not raw:
            raise ValueError("工作目录路径不能为空。")
        candidate = Path(raw).expanduser().resolve()
        if not candidate.exists() or not candidate.is_dir():
            raise ValueError(f"目录不存在或不可访问：{candidate}")
        old_session = self.session
        self.working_dir = candidate
        self.session = self._build_session()
        self.last_non_plan_permission_mode = self.session.permission_mode
        await old_session.aclose()

    def apply_mode(
        self,
        *,
        mode: Optional[str] = None,
        leader_role: Optional[str] = None,
        permission_mode: Optional[str] = None,
        plan_mode: Optional[bool] = None,
        auto_approve: Optional[bool] = None,
        has_reasoning_effort: bool = False,
        reasoning_effort: Optional[str] = None,
        role_reasoning_efforts: Optional[dict[str, Optional[str]]] = None,
        reset_reasoning: bool = False,
    ) -> None:
        if mode is not None:
            normalized = mode.strip().lower()
            allowed_modes = (*VALID_ROLES, "auto", "leader", "parallel")
            if normalized not in allowed_modes:
                raise ValueError(f"不支持的模式：{mode}")
            self.session.set_mode(normalized, leader_role=leader_role)
        elif leader_role is not None:
            try:
                self.session.leader_role = ModelRole(leader_role.strip().lower())
            except ValueError:
                raise ValueError(f"无效的 Leader 角色：{leader_role}")
        if reset_reasoning:
            self.session.reset_reasoning_overrides()
        if has_reasoning_effort:
            self.session.set_reasoning_effort(reasoning_effort)
        if role_reasoning_efforts:
            for r_key, r_val in role_reasoning_efforts.items():
                self.session.set_reasoning_effort(r_val, role=r_key)
        # 规划时更新全局开关仅改变之后的执行权限，不能解除正在生效的只读模式。
        execution_mode = (
            self.last_non_plan_permission_mode if self.session.plan_mode
            else self.session.permission_mode
        )
        if permission_mode is not None:
            self.session.permission_mode = permission_mode
        elif plan_mode is not None or auto_approve is not None:
            if auto_approve is True:
                execution_mode = "turbo"
            elif auto_approve is False and execution_mode == "turbo":
                execution_mode = "review"
            planning = self.session.plan_mode if plan_mode is None else bool(plan_mode)
            self.session.permission_mode = "plan" if planning else execution_mode
        self.last_non_plan_permission_mode = (
            execution_mode if self.session.plan_mode else self.session.permission_mode
        )

    async def close_session_sockets(self, session_token: str) -> None:
        targets = [
            (adapter, self._ws_sockets.get(adapter))
            for adapter, tok in list(self._ws_session_tokens.items())
            if tok == session_token
        ]
        for adapter, ws in targets:
            adapter.close()
            if ws is not None:
                with suppress(Exception):
                    await ws.close(code=4401, reason="Session revoked")

    async def aclose(self) -> None:
        self.auth.revoke_all_sessions()
        if self.active_adapter is not None:
            self.active_adapter.close()
        task = self.active_task
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await self.session.aclose()


def _extract_bearer_token(request: Request) -> Optional[str]:
    auth_header = (request.headers.get("authorization") or "").strip()
    if not auth_header:
        return None
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    if not token or any(ch.isspace() for ch in token):
        return None
    return token


def _require_auth(state: WorkbenchState, request: Request) -> str:
    token = _extract_bearer_token(request)
    if not token or not state.auth.validate_session(token):
        raise HTTPException(status_code=401, detail="未登录或会话已失效，请通过启动链接重新打开工作台。")
    return token


def _ensure_idle(state: WorkbenchState) -> None:
    if state.is_running():
        raise HTTPException(status_code=409, detail="当前有任务正在执行，请等待完成或先取消后再操作。")


@contextmanager
def _session_write_errors():
    try:
        yield
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="未找到该历史会话，请刷新列表后重试。") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="无法修改该历史会话，请检查存储路径和权限。") from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail="修改历史会话失败，请检查本地存储。") from exc


def _normalize_optional_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _validate_model_url(value: str, *, allow_insecure_http: bool = False) -> str:
    try:
        return validate_provider_base_url(value, allow_insecure_http=allow_insecure_http)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _format_storage_error(exc: OSError) -> str:
    if isinstance(exc, PermissionError):
        return (
            f"写入配置文件或凭据文件被拒绝：{exc}。"
            "请检查安全软件/受控文件夹访问或当前终端写入权限，"
            "或设置环境变量 HYDRA_HOME 指向可写目录（如 %LOCALAPPDATA%\\hydra-code）后重试。"
        )
    return f"写入配置文件或凭据文件失败：{exc}"


def create_app(
    config: Optional[Config] = None,
    working_dir: Optional[Path | str] = None,
    *,
    auto_approve: Optional[bool] = None,
    bootstrap_token: Optional[str] = None,
) -> FastAPI:
    """构建并返回 Hydra Code 本地工作台 FastAPI 应用。"""
    if config is None:
        loaded, _ = load_config_with_error()
        config = loaded
    resolved_dir = Path(working_dir).resolve() if working_dir else Path.cwd().resolve()
    state = WorkbenchState(
        config=config,
        working_dir=resolved_dir,
        auto_approve=auto_approve,
        bootstrap_token=bootstrap_token,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            await state.aclose()

    app = FastAPI(title="Hydra Code Workbench", version=__version__, lifespan=lifespan)
    app.state.workbench = state

    @app.middleware("http")
    async def _security_middleware(request: Request, call_next):
        error = _check_host_and_origin(
            request.headers,
            method=request.method,
            is_websocket=False,
            scheme=request.url.scheme,
        )
        if error:
            return JSONResponse(status_code=403, content={"detail": error})
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.get("/api/health")
    async def api_health():
        return {"status": "ok", "version": __version__}

    @app.get("/", response_model=None)
    async def index():
        index_file = STATIC_DIR / "index.html"
        if index_file.is_file():
            return FileResponse(index_file, headers={"Cache-Control": "no-store"})
        return HTMLResponse(_placeholder_html(), headers={"Cache-Control": "no-store"})

    @app.post("/api/auth/bootstrap")
    async def api_auth_bootstrap(body: BootstrapAuthRequest):
        issued = state.auth.redeem_bootstrap_token(body.token)
        if issued is None:
            raise HTTPException(status_code=403, detail="引导令牌无效或已被使用。")
        session_token, expires_in = issued
        return JSONResponse(
            content={"ok": True, "session_token": session_token, "expires_in": expires_in},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/auth/ws-ticket")
    async def api_auth_ws_ticket(request: Request):
        session_token = _require_auth(state, request)
        issued = state.auth.issue_ws_ticket(session_token)
        if issued is None:
            raise HTTPException(status_code=401, detail="未登录或会话已失效，请通过启动链接重新打开工作台。")
        ticket, expires_in = issued
        return JSONResponse(
            content={"ok": True, "ticket": ticket, "expires_in": expires_in},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/auth/logout")
    async def api_auth_logout(request: Request):
        session_token = _require_auth(state, request)
        state.auth.revoke_session(session_token)
        await state.close_session_sockets(session_token)
        return JSONResponse(
            content={"ok": True},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/config")
    async def api_get_config(request: Request):
        _require_auth(state, request)
        return state.serialize_config()

    @app.post("/api/models")
    async def api_create_model(request: Request, body: ModelCreateRequest):
        _require_auth(state, request)
        _ensure_idle(state)
        name = body.name.strip()
        if not name or name in (".", "..") or any(ch in name for ch in _MODEL_NAME_BAD_CHARS):
            raise HTTPException(status_code=400, detail="模型名称无效。")
        if name in state.config.models:
            raise HTTPException(status_code=409, detail=f"模型 '{name}' 已存在。")
        provider = body.provider.strip().lower()
        if provider not in SUPPORTED_PROVIDERS:
            raise HTTPException(status_code=400, detail=f"不支持的 provider：{body.provider}")
        base_url = _validate_model_url(
            body.base_url, allow_insecure_http=bool(body.allow_insecure_http)
        )
        model_name = body.model_name.strip()
        if not base_url or not model_name:
            raise HTTPException(status_code=400, detail="base_url 与 model_name 不能为空。")

        try:
            reasoning_preset = normalize_reasoning_preset(body.reasoning_preset, strict=True)
            reasoning_effort = normalize_reasoning_effort(body.reasoning_effort, strict=True)
            reasoning_field = validate_reasoning_field(
                body.reasoning_field,
                required=(reasoning_preset == "custom"),
            )
            reasoning_values = parse_reasoning_values_map(body.reasoning_values, strict=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        raw_key = (body.api_key or "").strip()
        raw_ref = (body.api_key_ref or "").strip()
        if not raw_key and raw_ref and not is_valid_secret_ref(raw_ref):
            raise HTTPException(status_code=400, detail="api_key_ref 格式非法，仅支持 dpapi:/keyring:/env: 引用。")
        candidate = copy.deepcopy(state.config)
        created_ref = state.stage_model_secret(name, raw_key) if raw_key else None
        profile = ModelProfile(
            name=name,
            provider=provider,
            api_key_ref=created_ref or raw_ref or None,
            base_url=base_url,
            model_name=model_name,
            max_tokens=body.max_tokens,
            description=_normalize_optional_str(body.description),
            input_price_per_1m=body.input_price_per_1m,
            output_price_per_1m=body.output_price_per_1m,
            cached_price_per_1m=body.cached_price_per_1m,
            currency=(body.currency or "USD").strip() or "USD",
            request_timeout=body.request_timeout,
            context_window=body.context_window,
            api_version=_normalize_optional_str(body.api_version),
            reasoning_preset=reasoning_preset,
            reasoning_effort=reasoning_effort,
            reasoning_field=reasoning_field,
            reasoning_values=reasoning_values,
            allow_insecure_http=bool(body.allow_insecure_http),
        )
        candidate.models[name] = profile
        state.commit_config(candidate, created_ref=created_ref)
        state.broadcast_state()
        return {
            "ok": True,
            "model": state._serialize_model(profile),
            "config": state.serialize_config(),
        }

    @app.put("/api/models/{name}")
    async def api_update_model(request: Request, name: str, body: ModelUpdateRequest):
        _require_auth(state, request)
        _ensure_idle(state)
        candidate = copy.deepcopy(state.config)
        profile = candidate.models.get(name)
        if profile is None:
            raise HTTPException(status_code=404, detail=f"未找到模型 '{name}'。")

        fields_set = body.model_fields_set
        try:
            if "provider" in fields_set and body.provider is not None:
                provider = body.provider.strip().lower()
                if provider not in SUPPORTED_PROVIDERS:
                    raise HTTPException(status_code=400, detail=f"不支持的 provider：{body.provider}")
                profile.provider = provider
            if "allow_insecure_http" in fields_set and body.allow_insecure_http is not None:
                profile.allow_insecure_http = bool(body.allow_insecure_http)
            if "base_url" in fields_set and body.base_url is not None:
                profile.base_url = _validate_model_url(
                    body.base_url, allow_insecure_http=profile.allow_insecure_http
                )
            elif "allow_insecure_http" in fields_set and profile.base_url:
                profile.base_url = _validate_model_url(
                    profile.base_url, allow_insecure_http=profile.allow_insecure_http
                )
            if "model_name" in fields_set and body.model_name is not None:
                val = body.model_name.strip()
                if not val:
                    raise HTTPException(status_code=400, detail="model_name 不能为空。")
                profile.model_name = val
            if "max_tokens" in fields_set:
                profile.max_tokens = body.max_tokens
            if "description" in fields_set:
                profile.description = _normalize_optional_str(body.description)
            if "input_price_per_1m" in fields_set:
                profile.input_price_per_1m = body.input_price_per_1m
            if "output_price_per_1m" in fields_set:
                profile.output_price_per_1m = body.output_price_per_1m
            if "cached_price_per_1m" in fields_set:
                profile.cached_price_per_1m = body.cached_price_per_1m
            if "currency" in fields_set and body.currency is not None:
                profile.currency = body.currency.strip() or "USD"
            if "request_timeout" in fields_set:
                profile.request_timeout = body.request_timeout
            if "context_window" in fields_set:
                profile.context_window = body.context_window
            if "api_version" in fields_set:
                profile.api_version = _normalize_optional_str(body.api_version)
            if "reasoning_preset" in fields_set and body.reasoning_preset is not None:
                profile.reasoning_preset = normalize_reasoning_preset(body.reasoning_preset, strict=True)
            if "reasoning_effort" in fields_set:
                profile.reasoning_effort = normalize_reasoning_effort(body.reasoning_effort, strict=True)
            if "reasoning_field" in fields_set:
                profile.reasoning_field = validate_reasoning_field(body.reasoning_field, required=False)
            if "reasoning_values" in fields_set:
                profile.reasoning_values = parse_reasoning_values_map(body.reasoning_values, strict=True)
            if profile.reasoning_preset == "custom":
                profile.reasoning_field = validate_reasoning_field(profile.reasoning_field, required=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        old_ref = profile.api_key_ref
        created_ref = None
        if body.clear_api_key:
            profile.api_key_ref = None
        elif body.api_key and body.api_key.strip():
            created_ref = state.stage_model_secret(name, body.api_key.strip())
            profile.api_key_ref = created_ref
        elif "api_key_ref" in fields_set:
            raw_ref = (body.api_key_ref or "").strip()
            if not raw_ref:
                profile.api_key_ref = None
            elif not is_valid_secret_ref(raw_ref):
                raise HTTPException(status_code=400, detail="api_key_ref 格式非法，仅支持 dpapi:/keyring:/env: 引用。")
            else:
                profile.api_key_ref = raw_ref

        state.commit_config(candidate, created_ref=created_ref)
        if old_ref and old_ref != profile.api_key_ref and not state.is_secret_ref_shared(old_ref):
            with suppress(OSError, RuntimeError):
                credential_store.delete_secret(old_ref)
        state.broadcast_state()
        return {
            "ok": True,
            "model": state._serialize_model(profile),
            "config": state.serialize_config(),
        }

    @app.delete("/api/models/{name}")
    async def api_delete_model(request: Request, name: str):
        _require_auth(state, request)
        _ensure_idle(state)
        candidate = copy.deepcopy(state.config)
        profile = candidate.models.pop(name, None)
        if profile is None:
            raise HTTPException(status_code=404, detail=f"未找到模型 '{name}'。")
        for role in candidate.role_configs.values():
            if role.use_model == name:
                role.use_model = None
        state.commit_config(candidate)
        if profile.api_key_ref and not state.is_secret_ref_shared(profile.api_key_ref):
            with suppress(OSError, RuntimeError):
                credential_store.delete_secret(profile.api_key_ref)
        state.broadcast_state()
        return {"ok": True, "config": state.serialize_config()}

    @app.post("/api/models/{name}/test")
    async def api_test_model(request: Request, name: str):
        _require_auth(state, request)
        profile = state.config.models.get(name)
        if profile is None:
            raise HTTPException(status_code=404, detail=f"未找到模型 '{name}'。")
        secret = credential_store.get_secret(profile.api_key_ref)
        if not secret:
            raise HTTPException(status_code=400, detail="该模型尚未配置可用凭据或对应环境变量未设置。")
        if not profile.base_url or not profile.model_name:
            raise HTTPException(status_code=400, detail="模型缺少 base_url 或 model_name。")

        timeout = min(20.0, float(profile.request_timeout or state.config.request_timeout or 20.0))
        try:
            client = create_client(
                api_key=secret,
                base_url=profile.base_url,
                model_name=profile.model_name,
                enable_reasoning=False,
                provider=profile.provider,
                request_timeout=timeout,
                api_version=profile.api_version,
                allow_insecure_http=profile.allow_insecure_http,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        started = time.perf_counter()
        try:
            reply = await client.chat(
                [Message(role=Role.USER, content="Hi")],
                max_tokens=16,
                temperature=0.0,
            )
            latency_ms = int((time.perf_counter() - started) * 1000)
            preview = _redact_secret((reply.content or "").strip()[:120], secret)
            return {
                "ok": True,
                "latency_ms": latency_ms,
                "model_name": profile.model_name,
                "reply_preview": preview,
                "error": "",
            }
        except Exception as exc:
            latency_ms = int((time.perf_counter() - started) * 1000)
            return {
                "ok": False,
                "latency_ms": latency_ms,
                "model_name": profile.model_name,
                "reply_preview": "",
                "error": _redact_secret(str(exc), secret),
            }
        finally:
            await client.aclose()

    @app.put("/api/roles")
    async def api_update_roles(request: Request, body: RolesUpdateRequest):
        _require_auth(state, request)
        _ensure_idle(state)
        candidate = copy.deepcopy(state.config)
        try:
            for role_name, model_name in body.roles.items():
                role_key = role_name.strip().lower()
                if role_key not in VALID_ROLES:
                    raise HTTPException(status_code=400, detail=f"无效的角色名：{role_name}")
                cleaned_model = (model_name or "").strip() if model_name is not None else ""
                candidate.bind_role_model(role_key, cleaned_model or None)
            if body.role_reasoning_efforts is not None:
                for role_name, raw_effort in body.role_reasoning_efforts.items():
                    role_key = role_name.strip().lower()
                    if role_key not in VALID_ROLES:
                        raise HTTPException(status_code=400, detail=f"无效的角色名：{role_name}")
                    candidate.role_configs[role_key].reasoning_effort = normalize_reasoning_effort(
                        raw_effort, strict=True
                    )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        state.commit_config(candidate)
        state.broadcast_state()
        return {"ok": True, "config": state.serialize_config()}

    @app.put("/api/settings")
    async def api_update_settings(request: Request, body: SettingsUpdateRequest):
        _require_auth(state, request)
        _ensure_idle(state)
        candidate = copy.deepcopy(state.config)
        fields_set = body.model_fields_set
        if "default_work_mode" in fields_set and body.default_work_mode is not None:
            mode = body.default_work_mode.strip().lower()
            if mode not in (*VALID_ROLES, "auto", "leader", "parallel"):
                raise HTTPException(status_code=400, detail=f"无效的默认模式：{mode}")
            candidate.default_work_mode = mode
        if "single_model_mode" in fields_set and body.single_model_mode is not None:
            candidate.single_model_mode = bool(body.single_model_mode)
        if "max_tokens" in fields_set and body.max_tokens is not None:
            candidate.max_tokens = body.max_tokens
        if "temperature" in fields_set and body.temperature is not None:
            candidate.temperature = body.temperature
        if "auto_approve" in fields_set and body.auto_approve is not None:
            candidate.auto_approve = body.auto_approve
        if "max_turns" in fields_set and body.max_turns is not None:
            candidate.max_turns = body.max_turns
        if "request_timeout" in fields_set:
            candidate.request_timeout = body.request_timeout
        if "auto_compact" in fields_set and body.auto_compact is not None:
            candidate.auto_compact = bool(body.auto_compact)
        if "verify_after_edit" in fields_set and body.verify_after_edit is not None:
            candidate.verify_after_edit = bool(body.verify_after_edit)
        if "default_reasoning_effort" in fields_set:
            try:
                candidate.default_reasoning_effort = normalize_reasoning_effort(
                    body.default_reasoning_effort, strict=True
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        state.commit_config(candidate)
        if body.auto_approve is not None:
            state.apply_mode(auto_approve=body.auto_approve)
            state.broadcast_state()
        return {"ok": True, "config": state.serialize_config(), "state": state.get_session_snapshot()}

    @app.get("/api/state")
    async def api_get_state(request: Request):
        _require_auth(state, request)
        return state.get_session_snapshot()

    @app.put("/api/workspace")
    async def api_switch_workspace(request: Request, body: WorkspaceUpdateRequest):
        _require_auth(state, request)
        _ensure_idle(state)
        try:
            await state.switch_workspace(body.working_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        state.broadcast_state()
        return {"ok": True, "state": state.get_session_snapshot()}

    @app.post("/api/workspace/browse")
    async def api_browse_workspace(request: Request, body: WorkspaceBrowseRequest):
        _require_auth(state, request)
        _ensure_idle(state)
        if state._browsing:
            raise HTTPException(status_code=409, detail="文件夹选择窗口已打开，请在资源管理器中完成选择。")
        state._browsing = True
        try:
            async with state.browse_lock:
                status, value = await _pick_directory_dialog(str(state.working_dir))
        finally:
            state._browsing = False

        if status == "cancelled":
            return {"ok": True, "cancelled": True, "supported": True, "path": ""}
        if status == "unsupported":
            return {"ok": False, "cancelled": False, "supported": False, "path": "", "error": value}
        if body.apply:
            if state.is_running() or state.turn_lock.locked():
                raise HTTPException(
                    status_code=409,
                    detail="当前有任务正在执行，无法切换工作目录，请等待完成或先取消。",
                )
            async with state.turn_lock:
                _ensure_idle(state)
                try:
                    await state.switch_workspace(value)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
            state.broadcast_state()
            return {
                "ok": True,
                "cancelled": False,
                "supported": True,
                "path": str(state.working_dir),
                "state": state.get_session_snapshot(),
            }
        return {"ok": True, "cancelled": False, "supported": True, "path": value}

    @app.post("/api/session/new")
    async def api_new_session(request: Request):
        _require_auth(state, request)
        _ensure_idle(state)
        state.reset_session()
        state.broadcast_state()
        return {"ok": True, "state": state.get_session_snapshot()}

    @app.put("/api/session/mode")
    async def api_session_mode(request: Request, body: ModeUpdateRequest):
        _require_auth(state, request)
        try:
            state.apply_mode(
                mode=body.mode,
                leader_role=body.leader_role,
                permission_mode=body.permission_mode,
                plan_mode=body.plan_mode,
                auto_approve=body.auto_approve,
                has_reasoning_effort=("reasoning_effort" in body.model_fields_set),
                reasoning_effort=body.reasoning_effort,
                role_reasoning_efforts=body.role_reasoning_efforts,
                reset_reasoning=body.reset_reasoning,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        state.broadcast_state()
        return {"ok": True, "state": state.get_session_snapshot()}

    @app.get("/api/sessions")
    async def api_list_sessions(
        request: Request,
        all: bool = Query(default=False),
        limit: int = Query(default=20, ge=0, le=100, description="返回条数，0 表示包含所有置顶和普通会话"),
    ):
        _require_auth(state, request)
        target_dir = None if all else str(state.working_dir)
        sessions, corrupted = session_store.list_sessions_with_report(working_dir=target_dir, limit=None)
        # 只改变工作台的展示顺序，命令行 /resume 留空时仍恢复最近使用的会话。
        sessions.sort(key=lambda item: not item["pinned"])
        return {
            "sessions": sessions[:limit] if limit else sessions,
            "corrupted": corrupted,
            "include_all": all,
            "working_dir": str(state.working_dir),
        }

    @app.put("/api/sessions/{session_id}/pin")
    async def api_pin_session(
        request: Request, session_id: str, body: SessionPinRequest, include_all: bool = False,
    ):
        _require_auth(state, request)
        with _session_write_errors():
            session_store.set_session_pinned(
                session_id, body.pinned, working_dir=None if include_all else str(state.working_dir),
            )
        state.broadcast_sessions_changed(session_id)
        return {"ok": True, "pinned": body.pinned}

    @app.delete("/api/sessions/{session_id}")
    async def api_delete_session(request: Request, session_id: str, include_all: bool = False):
        _require_auth(state, request)
        current = session_id == state.session.session_id
        if current and (state.is_running() or state.turn_lock.locked()):
            raise HTTPException(status_code=409, detail="请先停止当前任务，再删除该会话。")
        with _session_write_errors():
            session_store.delete_session(
                session_id, working_dir=None if include_all else str(state.working_dir),
            )
        if current:
            state.reset_session()
            state.broadcast_state()
            return {"ok": True, "state": state.get_session_snapshot()}
        state.broadcast_sessions_changed(session_id)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/resume")
    async def api_resume_session(request: Request, session_id: str, body: ResumeRequest):
        _require_auth(state, request)
        _ensure_idle(state)
        ok, message = state.session.load_from_store(session_id, include_all=body.include_all)
        if not ok:
            raise HTTPException(status_code=404, detail=message)
        state.broadcast_state()
        return {"ok": True, "message": message, "state": state.get_session_snapshot()}

    @app.get("/api/diff")
    async def api_diff(request: Request):
        _require_auth(state, request)
        checkpoints = state.session.coordinator.tool_registry.checkpoints
        items = checkpoints.get_latest_diff(str(state.working_dir))
        return {
            "checkpoint_count": checkpoints.checkpoint_count,
            "files": [
                {"path": rel, "status": status, "diff_lines": lines}
                for rel, status, lines in items
            ],
        }

    @app.post("/api/undo")
    async def api_undo(request: Request, body: UndoRequest):
        _require_auth(state, request)
        _ensure_idle(state)
        checkpoints = state.session.coordinator.tool_registry.checkpoints
        ok, logs = checkpoints.undo(steps=body.steps, force=body.force)
        state.broadcast_state()
        return {
            "ok": ok,
            "logs": logs,
            "checkpoint_count": checkpoints.checkpoint_count,
        }

    @app.post("/api/compact")
    async def api_compact(request: Request, body: CompactRequest):
        _require_auth(state, request)
        _ensure_idle(state)
        if state.turn_lock.locked():
            raise HTTPException(status_code=409, detail="当前已有任务正在执行，请等待完成或先取消。")
        async with state.turn_lock:
            _ensure_idle(state)
            state.active_task = asyncio.current_task()
            try:
                ok, message = await state.session.compact_conversation(body.focus)
                if ok:
                    state.session.save_to_store()
            finally:
                if state.active_task is asyncio.current_task():
                    state.active_task = None
                state.broadcast_state()
        return {"ok": ok, "message": message, "state": state.get_session_snapshot()}

    @app.get("/api/files")
    async def api_files(
        request: Request,
        prefix: str = Query(default=""),
        limit: int = Query(default=30, ge=1, le=200),
    ):
        _require_auth(state, request)
        files = _collect_workspace_files(state.working_dir, prefix, limit=limit)
        return {"files": files}

    @app.get("/api/stats")
    async def api_stats(request: Request):
        _require_auth(state, request)
        return {
            "turn": state.session.usage.turn_dict(),
            "session": state.session.usage.session_dict(),
            "memory": state.session.memory.get_stats(),
        }

    @app.get("/api/logs")
    async def api_get_logs(
        request: Request,
        limit: int = Query(default=500, ge=1, le=500),
    ):
        _require_auth(state, request)
        return {"logs": state.get_logs(limit)}

    @app.delete("/api/logs")
    async def api_clear_logs(request: Request):
        _require_auth(state, request)
        state.clear_logs()
        return {"ok": True}

    @app.websocket("/ws/session")
    async def ws_session(websocket: WebSocket):
        sec_error = _check_host_and_origin(
            websocket.headers,
            method="GET",
            is_websocket=True,
            scheme=websocket.url.scheme,
        )
        if sec_error:
            await websocket.close(code=4403, reason=sec_error)
            return
        ticket = websocket.query_params.get("ticket")
        session_token = state.auth.redeem_ws_ticket(ticket)
        if not session_token:
            await websocket.close(code=4401, reason="Unauthorized")
            return

        await websocket.accept()

        def _emit_live_metrics(include_workspace: bool = False) -> None:
            payload: dict[str, Any] = {
                "type": "stats_update",
                "stats": state.session.usage.session_dict(),
                "turn_stats": state.session.usage.turn_dict(),
                "checkpoint_count": state.session.coordinator.tool_registry.checkpoints.checkpoint_count,
                "work_history": _serialize_work_history(state.session.work_history),
            }
            if include_workspace:
                payload["working_dir"] = str(state.working_dir)
                payload["git_branch"] = _read_git_branch(state.working_dir)
                payload["instruction_files"] = list(state.session.loaded_instruction_files)
            adapter.emit(payload)

        adapter = WebUIAdapter(
            on_tool_result=lambda: _emit_live_metrics(include_workspace=True),
            on_log=state.record_log,
        )
        state._ws_adapters.add(adapter)
        state._ws_session_tokens[adapter] = session_token
        state._ws_sockets[adapter] = websocket
        conn_task: Optional[asyncio.Task[Any]] = None

        async def _sender():
            while True:
                event = await adapter.queue.get()
                batch = [event]
                while len(batch) < 64:
                    try:
                        batch.append(adapter.queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                merged: list[dict[str, Any]] = []
                for item in batch:
                    item_type = item.get("type")
                    if merged:
                        prev = merged[-1]
                        prev_type = prev.get("type")
                        if item_type in ("content_delta", "thinking_delta") and prev_type == item_type:
                            merged[-1] = {
                                **prev,
                                "delta": (prev.get("delta") or "") + (item.get("delta") or ""),
                                "total_chars": item.get("total_chars", prev.get("total_chars", 0)),
                            }
                            continue
                        if (
                            item_type == "tool_preparing"
                            and prev_type == "tool_preparing"
                            and prev.get("tool_name") == item.get("tool_name")
                        ):
                            merged[-1] = item
                            continue
                        if item_type == "monitor_update" and prev_type == "monitor_update":
                            merged[-1] = item
                            continue
                        if item_type == "stats_update" and prev_type == "stats_update":
                            ws_keep = (
                                {
                                    "working_dir": prev["working_dir"],
                                    "git_branch": prev.get("git_branch", ""),
                                    "instruction_files": prev.get("instruction_files", []),
                                }
                                if "working_dir" in prev and "working_dir" not in item
                                else {}
                            )
                            merged[-1] = {**item, **ws_keep}
                            continue
                    merged.append(item)
                for outgoing in merged:
                    try:
                        await websocket.send_json(outgoing)
                    except (TypeError, ValueError):
                        try:
                            await websocket.send_text(
                                json.dumps(outgoing, ensure_ascii=False, default=str)
                            )
                        except (WebSocketDisconnect, RuntimeError, OSError):
                            state._ws_adapters.discard(adapter)
                            adapter.close()
                            return
                        except (TypeError, ValueError):
                            continue
                    except (WebSocketDisconnect, RuntimeError, OSError):
                        state._ws_adapters.discard(adapter)
                        adapter.close()
                        return

        sender_task = asyncio.create_task(_sender())
        adapter.emit({"type": "connected", "state": state.get_session_snapshot()})

        def _emit_turn_complete():
            adapter.emit({
                "type": "turn_complete",
                "mode": state.session.mode_label,
                "session_key": state.get_session_key(),
                "response": state.session.last_response,
                "error": state.session.last_error,
                "save_error": state.session.last_save_error,
                "stats": state.session.usage.session_dict(),
                "turn_stats": state.session.usage.turn_dict(),
                "memory": state.session.memory.get_stats(),
                "checkpoint_count": state.session.coordinator.tool_registry.checkpoints.checkpoint_count,
                "work_history": _serialize_work_history(state.session.work_history),
            })

        async def _run_turn(content: str) -> None:
            try:
                async with state.turn_lock:
                    state.active_adapter = adapter
                    adapter.emit({
                        "type": "turn_start",
                        "session_id": state.session.session_id,
                        "working_dir": str(state.working_dir),
                        "git_branch": _read_git_branch(state.working_dir),
                        "mode": state.session.mode,
                        "preview": content[:60],
                    })
                    state.broadcast_state(exclude=adapter)
                    with (
                        state.session.usage.activate(),
                        use_ui(adapter, suppress_console=True),
                        stats.listen_stats_updates(_emit_live_metrics),
                    ):
                        await state.session.process_message(content)
                        state.session.save_to_store()
                        if state.session.last_error:
                            adapter.emit({"type": "error", "message": state.session.last_error})
            except asyncio.CancelledError:
                adapter.emit({"type": "cancelled", "message": "已取消当前生成。"})
                raise
            except Exception as exc:
                state.session.last_error = str(exc)
                adapter.emit({"type": "error", "message": str(exc)})
            finally:
                state.active_adapter = None
                if state.active_task is asyncio.current_task():
                    state.active_task = None
                _emit_turn_complete()
                state.broadcast_state(exclude=adapter)

        async def _run_plan(requirement: str) -> None:
            try:
                async with state.turn_lock:
                    state.active_adapter = adapter
                    adapter.emit({
                        "type": "turn_start",
                        "session_id": state.session.session_id,
                        "working_dir": str(state.working_dir),
                        "git_branch": _read_git_branch(state.working_dir),
                        "mode": state.session.mode,
                        "preview": f"[规划] {requirement}"[:60],
                    })
                    state.broadcast_state(exclude=adapter)
                    with (
                        state.session.usage.activate(),
                        use_ui(adapter, suppress_console=True),
                        stats.listen_stats_updates(_emit_live_metrics),
                    ):
                        stats.reset_stats()
                        state.session.last_response = ""
                        state.session.last_save_error = None
                        state.session.coordinator.tool_registry.begin_turn(requirement[:60])
                        adapter.print_turn_header("只读规划模式 (/plan)")
                        feedback = ""
                        prev_plan = ""
                        while True:
                            plan_text = await state.session.generate_plan(
                                requirement,
                                revision_feedback=feedback,
                                previous_plan=prev_plan,
                            )
                            if state.session.last_error or not plan_text.strip():
                                state.session.last_error = state.session.last_error or "未生成有效方案。"
                                state.session.last_response = ""
                                adapter.emit({"type": "error", "message": state.session.last_error})
                                break
                            adapter.emit({"type": "plan_ready", "plan_text": plan_text})
                            choice, feedback = await adapter.confirm_plan_execution(plan_text)
                            if choice == "execute":
                                if state.session.plan_mode:
                                    state.apply_mode(permission_mode=state.last_non_plan_permission_mode)
                                state.broadcast_state()
                                exec_prompt = (
                                    f"{requirement}\n\n"
                                    f"请严格按以下已批准方案执行并完成验证：\n{plan_text}"
                                )
                                await state.session.process_message(exec_prompt)
                                state.session.save_to_store()
                                if state.session.last_error:
                                    adapter.emit({"type": "error", "message": state.session.last_error})
                                break
                            if choice == "revise":
                                prev_plan = plan_text
                                continue
                            adapter.emit({"type": "plan_cancelled", "message": "已取消执行该方案。"})
                            break
            except asyncio.CancelledError:
                adapter.emit({"type": "cancelled", "message": "已取消当前规划。"})
                raise
            except Exception as exc:
                state.session.last_error = str(exc)
                adapter.emit({"type": "error", "message": str(exc)})
            finally:
                state.active_adapter = None
                if state.active_task is asyncio.current_task():
                    state.active_task = None
                _emit_turn_complete()
                state.broadcast_state(exclude=adapter)

        try:
            while True:
                msg = await websocket.receive_json()
                if not state.auth.validate_session(session_token):
                    await websocket.close(code=4401, reason="Session expired")
                    break
                if not isinstance(msg, dict):
                    continue
                msg_type = str(msg.get("type") or "").strip()

                if msg_type == "user_message":
                    content = str(msg.get("content") or "").strip()
                    if not content:
                        adapter.emit({"type": "error", "message": "消息内容不能为空。"})
                        continue
                    if state.is_running() or state.turn_lock.locked():
                        adapter.emit({"type": "error", "message": "当前已有任务正在执行，请等待完成或先取消。"})
                        continue
                    runner = _run_plan(content) if state.session.plan_mode else _run_turn(content)
                    conn_task = asyncio.create_task(runner)
                    state.active_task = conn_task

                elif msg_type == "plan_request":
                    requirement = str(msg.get("content") or "").strip()
                    if not requirement:
                        adapter.emit({"type": "error", "message": "规划需求不能为空。"})
                        continue
                    if state.is_running() or state.turn_lock.locked():
                        adapter.emit({"type": "error", "message": "当前已有任务正在执行，请等待完成或先取消。"})
                        continue
                    conn_task = asyncio.create_task(_run_plan(requirement))
                    state.active_task = conn_task

                elif msg_type == "cancel":
                    adapter.cancel_pending()
                    if conn_task is not None and not conn_task.done():
                        conn_task.cancel()
                    elif state.is_running():
                        if state.active_adapter is not None:
                            state.active_adapter.cancel_pending()
                        if state.active_task is not None and not state.active_task.done():
                            state.active_task.cancel()
                    else:
                        adapter.emit({"type": "state_update", "state": state.get_session_snapshot()})

                elif msg_type == "mode_switch":
                    try:
                        role_efforts = msg.get("role_reasoning_efforts")
                        if role_efforts is not None and not isinstance(role_efforts, dict):
                            raise ValueError("role_reasoning_efforts 必须是对象。")
                        state.apply_mode(
                            mode=msg.get("mode"),
                            leader_role=msg.get("leader_role"),
                            permission_mode=msg.get("permission_mode"),
                            plan_mode=msg.get("plan_mode"),
                            auto_approve=msg.get("auto_approve"),
                            has_reasoning_effort=("reasoning_effort" in msg),
                            reasoning_effort=msg.get("reasoning_effort"),
                            role_reasoning_efforts=role_efforts,
                            reset_reasoning=bool(msg.get("reset_reasoning", False)),
                        )
                        adapter.emit({
                            "type": "state_update",
                            "reason": "mode_switch",
                            "state": state.get_session_snapshot(),
                        })
                        state.broadcast_state(exclude=adapter)
                    except ValueError as exc:
                        adapter.emit({"type": "error", "message": str(exc)})

                elif msg_type == "approval_response":
                    req_id = str(msg.get("request_id") or "")
                    adapter.resolve_interaction(req_id, msg.get("decision"))

                elif msg_type == "ask_user_response":
                    req_id = str(msg.get("request_id") or "")
                    adapter.resolve_interaction(req_id, msg.get("answer", ""))

                elif msg_type in ("loop_response", "plan_response"):
                    req_id = str(msg.get("request_id") or "")
                    adapter.resolve_interaction(
                        req_id,
                        {"action": msg.get("action"), "text": msg.get("text", "")},
                    )
        except WebSocketDisconnect:
            pass
        finally:
            state._ws_adapters.discard(adapter)
            state._ws_session_tokens.pop(adapter, None)
            state._ws_sockets.pop(adapter, None)
            adapter.close()
            if conn_task is not None and not conn_task.done():
                conn_task.cancel()
                with suppress(asyncio.CancelledError):
                    await conn_task
            if state.active_task is conn_task:
                state.active_task = None
            sender_task.cancel()
            with suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError, OSError):
                await sender_task

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app


def _bind_loopback_socket(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    return sock


def run_web_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    open_browser: bool = True,
    working_dir: Optional[Path | str] = None,
    auto_approve: Optional[bool] = None,
) -> None:
    """启动仅监听回环地址的 Hydra Code 本地工作台服务。"""
    import uvicorn

    safe_host = validate_bind_host(host)
    if port < 0 or port > 65535:
        raise ValueError("端口必须在 0 到 65535 之间。")

    config, config_err = load_config_with_error()
    if config_err:
        print(f"提示：{config_err}，将在默认配置下启动工作台。")

    app = create_app(
        config=config,
        working_dir=working_dir,
        auto_approve=auto_approve,
    )
    bootstrap_token = app.state.workbench.auth.bootstrap_token

    sock = _bind_loopback_socket(safe_host, port)
    actual_port = sock.getsockname()[1]
    url_host = f"[{safe_host}]" if ":" in safe_host else safe_host
    launch_url = f"http://{url_host}:{actual_port}/#token={bootstrap_token}"

    print(f"Hydra Code 本地工作台已启动（仅限本机访问）：{launch_url}")
    print("提示：访问链接为一次性引导令牌，浏览器打开后会自动换取同源会话令牌。")

    if open_browser:
        timer = threading.Timer(0.4, lambda: webbrowser.open(launch_url))
        timer.daemon = True
        timer.start()

    uvicorn_config = uvicorn.Config(
        app,
        host=safe_host,
        port=actual_port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uvicorn_config)
    try:
        asyncio.run(server.serve(sockets=[sock]))
    finally:
        sock.close()
