"""Collect the bounded, ordered diagnostic record of one wake."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic
from typing import Any

MAX_TRACE_BYTES = 1024 * 1024
PROMPT_BYTES = 128 * 1024
# A run has at most three prompts and four steps. Leave room for timings,
# accounting and errors even when CLI output fills the event budget.
EVENT_BYTES = MAX_TRACE_BYTES - 3 * PROMPT_BYTES - 64 * 1024
ERROR_CHARS = 1000


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _elapsed_ms(start: float) -> int:
    return round((monotonic() - start) * 1000)


class TraceStep:
    def __init__(self, trace: RunTrace, name: str, prompt: str | None) -> None:
        self.trace = trace
        self.started = monotonic()
        self.cumulative_cost_usd: float | None = None
        self.session_id: str | None = None
        self.data: dict[str, Any] = {
            "name": name,
            "offset_ms": _elapsed_ms(trace.started),
            "duration_ms": None,
            "status": "running",
            "error": None,
            "cost_usd": None,
            "reported_total_cost_usd": None,
            "usage": None,
            "events": [],
            "events_omitted": 0,
        }
        if prompt is not None:
            self.data["prompt_bytes"] = len(prompt.encode("utf-8"))
            size = len(_json(prompt))
            self.data["prompt_truncated"] = size > PROMPT_BYTES
            if size > PROMPT_BYTES:
                # Find a character boundary whose JSON encoding fits.
                low, high = 0, min(len(prompt), PROMPT_BYTES)
                while low < high:
                    middle = (low + high + 1) // 2
                    if len(_json(prompt[:middle])) <= PROMPT_BYTES:
                        low = middle
                    else:
                        high = middle - 1
                prompt = prompt[:low]
                trace.truncated = True
            self.data["prompt"] = prompt

    def event(self, data: dict[str, Any]) -> None:
        entry = {"offset_ms": _elapsed_ms(self.started), "data": data}
        try:
            size = len(_json(entry)) + 1  # include the array separator
        except (ValueError, RecursionError):
            size = EVENT_BYTES + 1
        if size > self.trace.event_bytes_left:
            self.trace.truncated = True
            self.data["events_omitted"] += 1
            return
        self.trace.event_bytes_left -= size
        self.data["events"].append(entry)


class RunTrace:
    def __init__(self) -> None:
        self.started = monotonic()
        self.event_bytes_left = EVENT_BYTES
        self.truncated = False
        self.steps: list[dict[str, Any]] = []
        self.skipped: dict[str, dict[str, int]] = {}
        self.look: dict[str, int | bool] | None = None

    @property
    def thought_ms(self) -> int:
        return sum(
            step["duration_ms"] or 0
            for step in self.steps
            if step["name"] in ("generate", "recheck", "look")
        )

    def error_text(self, text: str) -> str:
        if len(text) > ERROR_CHARS:
            self.truncated = True
            text = text[:ERROR_CHARS] + "…"
        return text.encode("utf-8", errors="replace").decode("utf-8")

    @contextmanager
    def step(self, name: str, prompt: str | None = None) -> Iterator[TraceStep]:
        step = TraceStep(self, name, prompt)
        self.steps.append(step.data)
        try:
            yield step
        except asyncio.CancelledError:
            step.data["status"] = "interrupted"
            raise
        except TimeoutError:
            step.data.update(status="timeout", error="timed out")
            raise
        except Exception as exc:
            step.data.update(status="error", error=self.error_text(str(exc)))
            raise
        else:
            step.data["status"] = "ok"
        finally:
            step.data["duration_ms"] = _elapsed_ms(step.started)

    def dump(self, *, finished: bool = False) -> str:
        return _json(
            {
                "duration_ms": _elapsed_ms(self.started) if finished else None,
                "truncated": self.truncated,
                "skipped": self.skipped,
                "look": self.look,
                "steps": self.steps,
            }
        )
