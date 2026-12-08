"""The adapter contract: given a prompt, wake an agent and stream back its reply."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from math import isfinite
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class Delta:
    """A piece of the reply as it is being written."""

    text: str


@dataclass(frozen=True)
class Final:
    """The complete reply. Adapters must end every successful run with exactly one Final."""

    text: str
    cost_usd: float | None = None
    # True when cost_usd is the session's running total rather than this run's spend
    # (Claude Code reports the cumulative cost of a resumed session).
    cost_is_cumulative: bool = False
    session_id: str | None = None


@dataclass(frozen=True)
class CliEvent:
    """An event for the run log, with optional accounting from the CLI."""

    data: dict[str, Any]
    usage: dict[str, int] | None = None
    cumulative_cost_usd: float | None = None
    session_id: str | None = None


def token_usage(data: object, **fields: str) -> dict[str, int] | None:
    if not isinstance(data, dict):
        return None
    usage = {
        name: value
        for name, key in fields.items()
        if type(value := data.get(key)) is int and 0 <= value < 2**63
    }
    return usage or None


def dollar_amount(value: object) -> float | None:
    if type(value) in (int, float) and 0 <= value < 1e100 and isfinite(value):
        return float(value)
    return None


AdapterEvent = Delta | Final | CliEvent


class AdapterError(Exception):
    """The agent could not be woken or did not produce a reply."""


class Adapter(Protocol):
    def run(self, prompt: str) -> AsyncIterator[AdapterEvent]:
        """Yield Delta and CliEvent as available, then one Final. Raise AdapterError on failure.

        The caller enforces the timeout by cancelling the iteration; implementations must
        clean up (kill subprocesses) when cancelled.
        """
        ...


@runtime_checkable
class SessionAdapter(Adapter, Protocol):
    def run_session(self, prompt: str, session_id: str | None) -> AsyncIterator[AdapterEvent]:
        """Resume the given ID, or open a session when it is None and return its ID in Final."""
        ...
