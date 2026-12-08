"""Open or resume a Codex session with `codex exec`.

The final reply is read from the `-o/--output-last-message` file, which does not depend on
the JSON event schema. `--json` events supply the trace, usage, early text and errors.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ..config import CodexCliAdapter as CodexCliConfig
from .base import AdapterError, AdapterEvent, CliEvent, Delta, Final, token_usage
from .subprocess_util import Process


def build_argv(config: CodexCliConfig, output_file: Path, session_id: str | None) -> list[str]:
    argv = [config.executable, "exec"]
    if config.profile:
        argv += ["-p", config.profile]
    argv += ["-s", config.sandbox]
    if session_id is not None:
        argv.append("resume")
    argv += [
        "--skip-git-repo-check",
        "--json",
        "-o",
        str(output_file),
        *config.extra_args,
    ]
    if session_id is not None:
        argv.append(session_id)
    return [*argv, "-"]


def _event_text(event: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (agent message text, error message) found in one JSON event, if any."""
    kind = event.get("type")
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    if kind == "item.completed" and item.get("type") == "agent_message":
        text = item.get("text")
        return (text if isinstance(text, str) else None), None
    if kind in ("error", "turn.failed"):
        err = event.get("error")
        msg = err.get("message") if isinstance(err, dict) else event.get("message")
        return None, str(msg) if msg else kind
    return None, None


class CodexCliAdapter:
    def __init__(self, config: CodexCliConfig) -> None:
        self.config = config

    def run(self, prompt: str) -> AsyncIterator[AdapterEvent]:
        return self.run_session(prompt, self.config.session_id)

    async def run_session(self, prompt: str, session_id: str | None) -> AsyncIterator[AdapterEvent]:
        errors: list[str] = []
        thread_id = None
        completed = False
        cwd = str(self.config.cwd) if self.config.cwd else None
        with tempfile.TemporaryDirectory(prefix="lounge-codex-") as tmp:
            out = Path(tmp) / "reply.txt"
            argv = build_argv(self.config, out, session_id)
            try:
                async with Process(argv, prompt, cwd=cwd) as proc:
                    async for line in proc.lines():
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        usage = None
                        kind = event.get("type")
                        if (
                            kind == "thread.started"
                            and isinstance(value := event.get("thread_id"), str)
                            and value.strip()
                        ):
                            thread_id = value
                        if kind == "turn.completed":
                            completed = True
                            usage = token_usage(
                                event.get("usage"),
                                input_tokens="input_tokens",
                                output_tokens="output_tokens",
                                cache_read_input_tokens="cached_input_tokens",
                            )
                        yield CliEvent(event, usage=usage)
                        text, error = _event_text(event)
                        if text:
                            yield Delta(text)
                        if error:
                            errors.append(error)
                    code, err = await proc.finish()
                    yield CliEvent({"type": "process.exit", "returncode": code, "stderr": err})
            except OSError as exc:
                raise AdapterError(f"could not start {self.config.executable!r}: {exc}") from exc
            reply = out.read_text(encoding="utf-8") if out.exists() else ""

        if code != 0 or not reply.strip() or (session_id is None and not completed):
            detail = "; ".join(errors) or err.strip() or "empty reply"
            raise AdapterError(f"codex exited with {code}: {detail}")
        if session_id is None and thread_id is None:
            raise AdapterError("codex did not report the new thread ID")
        yield Final(reply.strip(), session_id=thread_id or session_id)
