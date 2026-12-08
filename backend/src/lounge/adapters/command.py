"""Run any program: the prompt goes to stdin, stdout is the reply (streamed as it arrives)."""

from __future__ import annotations

from collections.abc import AsyncIterator

from ..config import CommandAdapter as CommandAdapterConfig
from .base import AdapterError, AdapterEvent, CliEvent, Delta, Final
from .subprocess_util import Process


class CommandAdapter:
    def __init__(self, config: CommandAdapterConfig) -> None:
        self.argv = [*config.argv, *config.extra_args]
        self.cwd = str(config.cwd) if config.cwd else None

    async def run(self, prompt: str) -> AsyncIterator[AdapterEvent]:
        parts: list[str] = []
        try:
            async with Process(self.argv, prompt, cwd=self.cwd) as proc:
                async for text in proc.chunks():
                    parts.append(text)
                    yield CliEvent({"type": "stdout", "text": text})
                    yield Delta(text)
                code, err = await proc.finish()
                yield CliEvent({"type": "process.exit", "returncode": code, "stderr": err})
        except OSError as exc:
            raise AdapterError(f"could not start {self.argv[0]!r}: {exc}") from exc
        if code != 0:
            raise AdapterError(f"{self.argv[0]} exited with {code}: {err.strip()}")
        yield Final("".join(parts))
