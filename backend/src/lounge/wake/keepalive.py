"""Run a private Claude cache refresh and record the request's usage and cost."""

import asyncio
import logging
from contextlib import aclosing

from ..adapters.base import AdapterError, CliEvent, Final
from ..adapters.claude_cli import ClaudeCliAdapter
from ..store import Store
from .trace import RunTrace

log = logging.getLogger(__name__)
PROMPT = "（续缓存，不用回复）"


async def refresh_cache(
    store: Store, adapter: ClaudeCliAdapter, agent_id: str, session_id: str, day: str
) -> None:
    run_id = await store.start_run(agent_id, "keepalive", day)
    trace = RunTrace()
    status, error = "error", None
    total = None
    try:
        with trace.step("keepalive", PROMPT) as step:
            async with (
                aclosing(adapter.run_keepalive(PROMPT, session_id)) as events,
                asyncio.timeout(adapter.config.timeout_seconds),
            ):
                async for event in events:
                    if isinstance(event, CliEvent) and event.data.get("type") == "result":
                        total = event.cumulative_cost_usd
                        step.data["usage"] = event.usage
                        step.event({"type": "result", "session_id": event.session_id})
                    elif isinstance(event, Final):
                        total = event.cost_usd
            if not (step.data["usage"] or {}).get("cache_read_input_tokens"):
                raise AdapterError("Claude reported no cached input")
        status = "ok"
    except asyncio.CancelledError:
        status, error = "interrupted", "lounge shut down"
        raise
    except TimeoutError:
        status, error = "timeout", "Claude keepalive timed out"
    except Exception as exc:  # noqa: BLE001 - account for usage even when the fork fails
        error = trace.error_text(str(exc))
    finally:
        if error is not None:
            log.warning("keepalive of %s failed (%s): %s", agent_id, status, error)
        if total is not None:
            # A fork inherits the source's total but never advances the source's transcript.
            step.data["reported_total_cost_usd"] = total
            step.data["cost_usd"] = await store.claude_cost_delta(session_id, total, update=False)
        await store.finish_run(
            run_id,
            status,
            cost_usd=step.data["cost_usd"],
            error=error,
            counts_as_turn=False,
            trace=trace.dump(finished=True),
        )
