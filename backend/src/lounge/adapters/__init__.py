"""Adapters wake an agent with a prompt and stream back its reply."""

from __future__ import annotations

from collections.abc import AsyncIterator

from ..config import AdapterConfig
from ..config import CommandAdapter as CommandAdapterConfig
from .base import Adapter, AdapterError, AdapterEvent, Delta, Final
from .command import CommandAdapter

__all__ = ["Adapter", "AdapterError", "AdapterEvent", "Delta", "Final", "build_adapter"]


class _NotYetAvailable:
    def __init__(self, kind: str) -> None:
        self.kind = kind

    async def run(self, prompt: str) -> AsyncIterator[AdapterEvent]:
        raise AdapterError(f"adapter type {self.kind!r} is not implemented yet")
        yield  # pragma: no cover - makes this an async generator


def build_adapter(config: AdapterConfig) -> Adapter:
    if isinstance(config, CommandAdapterConfig):
        return CommandAdapter(config)
    return _NotYetAvailable(config.type)
