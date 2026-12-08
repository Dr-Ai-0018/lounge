"""Adapters wake an agent with a prompt and stream back its reply."""

from __future__ import annotations

from ..config import AdapterConfig
from ..config import ClaudeCliAdapter as ClaudeCliConfig
from ..config import CodexCliAdapter as CodexCliConfig
from ..config import CommandAdapter as CommandAdapterConfig
from .base import Adapter, AdapterError, AdapterEvent, CliEvent, Delta, Final, SessionAdapter
from .claude_cli import ClaudeCliAdapter
from .codex_cli import CodexCliAdapter
from .command import CommandAdapter

__all__ = [
    "Adapter",
    "AdapterError",
    "AdapterEvent",
    "CliEvent",
    "Delta",
    "Final",
    "SessionAdapter",
    "build_adapter",
]


def build_adapter(config: AdapterConfig) -> Adapter:
    if isinstance(config, ClaudeCliConfig):
        return ClaudeCliAdapter(config)
    if isinstance(config, CodexCliConfig):
        return CodexCliAdapter(config)
    if isinstance(config, CommandAdapterConfig):
        return CommandAdapter(config)
    raise TypeError(f"unknown adapter config {type(config).__name__}")
