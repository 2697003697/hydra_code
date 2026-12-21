"""Configurable model roles shared by the CLI and collaboration modes."""

from enum import Enum


class ModelRole(Enum):
    CHAT = "chat"
    FAST = "fast"
    PRO = "pro"
    SONNET = "sonnet"
    OPUS = "opus"
