"""Shared helpers for adapters that drive a local CLI."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Sequence

STDERR_TAIL = 2000
# Generous: one stream-json event can carry a whole tool result.
LINE_LIMIT = 16 * 1024 * 1024


class Process:
    """A child process with stdin fed once, stdout read incrementally and stderr captured.

    Use as an async context manager: leaving the block (normally, on error or on
    cancellation) kills the process if it is still running.
    """

    def __init__(self, argv: Sequence[str], stdin_text: str, cwd: str | None = None) -> None:
        self.argv = list(argv)
        self.stdin_text = stdin_text
        self.cwd = cwd
        self.proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[bytes] | None = None

    async def __aenter__(self) -> Process:
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.cwd,
            limit=LINE_LIMIT,
            start_new_session=True,
        )
        assert self.proc.stdin and self.proc.stderr
        self._stderr_task = asyncio.create_task(self.proc.stderr.read())
        try:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.proc.stdin.write(self.stdin_text.encode("utf-8"))
                await self.proc.stdin.drain()
        except asyncio.CancelledError:
            await self.__aexit__()
            raise
        self.proc.stdin.close()
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.proc and self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()
            await self.proc.wait()
        if self._stderr_task and not self._stderr_task.done():
            self._stderr_task.cancel()

    async def chunks(self) -> AsyncIterator[str]:
        assert self.proc and self.proc.stdout
        decoder = _Utf8()
        while chunk := await self.proc.stdout.read(4096):
            if text := decoder.feed(chunk):
                yield text
        if tail := decoder.flush():
            yield tail

    async def lines(self) -> AsyncIterator[str]:
        assert self.proc and self.proc.stdout
        while line := await self.proc.stdout.readline():
            yield line.decode("utf-8", errors="replace").rstrip("\r\n")

    async def finish(self) -> tuple[int, str]:
        """Wait for exit; return (returncode, stderr tail)."""
        assert self.proc
        code = await self.proc.wait()
        err = await self._stderr_task if self._stderr_task else b""
        return code, err.decode("utf-8", errors="replace")[-STDERR_TAIL:]


class _Utf8:
    """Incremental UTF-8 decoding so multi-byte characters split across reads survive."""

    def __init__(self) -> None:
        import codecs

        self._dec = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def feed(self, data: bytes) -> str:
        return self._dec.decode(data)

    def flush(self) -> str:
        return self._dec.decode(b"", final=True)
