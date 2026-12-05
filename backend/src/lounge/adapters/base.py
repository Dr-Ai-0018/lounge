"""The adapter contract: given a prompt, wake an agent and stream back its reply."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Delta:
    """A piece of the reply as it is being written."""

    text: str


@dataclass(frozen=True)
class Final:
    """The complete reply. Adapters must end every successful run with exactly one Final."""

    text: str
    cost_usd: float | None = None


AdapterEvent = Delta | Final


class AdapterError(Exception):
    """The agent could not be woken or did not produce a reply."""


class Adapter(Protocol):
    def run(self, prompt: str) -> AsyncIterator[AdapterEvent]:
        """Yield zero or more Delta events, then one Final. Raise AdapterError on failure.

        The caller enforces the timeout by cancelling the iteration; implementations must
        clean up (kill subprocesses) when cancelled.
        """
        ...
