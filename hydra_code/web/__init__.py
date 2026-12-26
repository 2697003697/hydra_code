"""Hydra Code 本地 Web 工作台模块。"""

from .ui_adapter import WebUIAdapter

__all__ = ["WebUIAdapter", "create_app", "run_web_server"]


def __getattr__(name: str):
    # 延迟导入 FastAPI 服务，避免未启用 Web 模式时产生额外启动开销
    if name in ("create_app", "run_web_server"):
        from . import server

        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
