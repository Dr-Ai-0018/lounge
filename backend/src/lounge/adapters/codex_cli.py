"""Wake a Codex session with `codex exec resume`.

The final reply is read from the `-o/--output-last-message` file, which does not depend on
the JSON event schema. `--json` events are scanned only for an early copy of the reply
(shown as one delta) and for error messages.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ..config import CodexCliAdapter as CodexCliConfig
from .base import AdapterError, AdapterEvent, Delta, Final
from .subprocess_util import Process


def build_argv(config: CodexCliConfig, output_file: Path) -> list[str]:
    argv = [config.executable, "exec"]
    if config.profile:
        argv += ["-p", config.profile]
    argv += [
        "-s",
        config.sandbox,
        "resume",
        "--skip-git-repo-check",
        "--json",
        "-o",
        str(output_file),
        *config.extra_args,
        config.session_id,
        "-",
    ]
    return argv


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

    async def run(self, prompt: str) -> AsyncIterator[AdapterEvent]:
        errors: list[str] = []
        cwd = str(self.config.cwd) if self.config.cwd else None
        with tempfile.TemporaryDirectory(prefix="lounge-codex-") as tmp:
            out = Path(tmp) / "reply.txt"
            argv = build_argv(self.config, out)
            try:
                async with Process(argv, prompt, cwd=cwd) as proc:
                    async for line in proc.lines():
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        text, error = _event_text(event)
                        if text:
                            yield Delta(text)
                        if error:
                            errors.append(error)
                    code, err = await proc.finish()
            except OSError as exc:
                raise AdapterError(f"could not start {self.config.executable!r}: {exc}") from exc
            reply = out.read_text(encoding="utf-8") if out.exists() else ""

        if code != 0 or not reply.strip():
            detail = "; ".join(errors) or err.strip() or "empty reply"
            raise AdapterError(f"codex exited with {code}: {detail}")
        yield Final(reply.strip())
