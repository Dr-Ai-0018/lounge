"""Wake a Claude Code session with `claude -p --resume`, streaming the reply.

Output is `--output-format stream-json`: partial text arrives as `stream_event` lines
carrying `content_block_delta`/`text_delta`, and the run ends with a `result` line whose
`result` field is the authoritative final text. `total_cost_usd` is the running total for
the whole session (it includes earlier runs), so the engine turns it into a per-run delta.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from ..config import ClaudeCliAdapter as ClaudeCliConfig
from .base import AdapterError, AdapterEvent, CliEvent, Delta, Final, dollar_amount, token_usage
from .subprocess_util import Process


def build_argv(config: ClaudeCliConfig) -> list[str]:
    argv = [
        config.executable,
        "-p",
        "--resume",
        config.session_id,
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
    ]
    if config.max_budget_usd is not None:
        argv += ["--max-budget-usd", f"{config.max_budget_usd:g}"]
    if not config.allow_tools:
        argv += ["--tools", "", "--strict-mcp-config"]
    return argv + config.extra_args


def text_delta(event: dict[str, Any]) -> str | None:
    if event.get("type") != "stream_event":
        return None
    inner = event.get("event") or {}
    delta = inner.get("delta") or {}
    if inner.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
        text = delta.get("text")
        return text if isinstance(text, str) else None
    return None


class ClaudeCliAdapter:
    def __init__(self, config: ClaudeCliConfig) -> None:
        self.config = config
        self.argv = build_argv(config)

    async def run(self, prompt: str) -> AsyncIterator[AdapterEvent]:
        result: dict[str, Any] | None = None
        cwd = str(self.config.cwd) if self.config.cwd else None
        try:
            async with Process(self.argv, prompt, cwd=cwd) as proc:
                async for line in proc.lines():
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if event.get("type") == "result":
                        result = event
                        session_id = event.get("session_id")
                        yield CliEvent(
                            event,
                            usage=token_usage(
                                event.get("usage"),
                                input_tokens="input_tokens",
                                output_tokens="output_tokens",
                                cache_read_input_tokens="cache_read_input_tokens",
                                cache_write_input_tokens="cache_creation_input_tokens",
                            ),
                            cumulative_cost_usd=dollar_amount(event.get("total_cost_usd")),
                            session_id=session_id if isinstance(session_id, str) else None,
                        )
                    else:
                        yield CliEvent(event)
                    if (text := text_delta(event)) is not None:
                        yield Delta(text)
                code, err = await proc.finish()
                yield CliEvent({"type": "process.exit", "returncode": code, "stderr": err})
        except OSError as exc:
            raise AdapterError(f"could not start {self.config.executable!r}: {exc}") from exc

        if result is None:
            raise AdapterError(f"claude exited with {code} without a result: {err.strip()}")
        cost = dollar_amount(result.get("total_cost_usd"))
        if result.get("is_error") or result.get("subtype") != "success":
            detail = result.get("result") or result.get("errors") or err.strip()
            raise AdapterError(f"claude run failed ({result.get('subtype')}): {detail}")
        text = result.get("result")
        if not isinstance(text, str):
            raise AdapterError("claude result has no text")
        yield Final(text, cost_usd=cost, cost_is_cumulative=True)
