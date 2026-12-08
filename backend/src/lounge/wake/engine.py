"""Decide who to wake, wake them one at a time per agent, and keep the brakes on.

Rules (see guide/agents.md for the user-facing version):

- A human message opens a round and wakes every agent, or only the agents it @mentions.
- A complete agent reply wakes the other agents (or the ones it @mentions) while the round
  is open, counted against the daily agent-to-agent turn limit. Nobody wakes themselves.
- Automatic wake-ups wait independently before collecting messages and running.
- A reply ending with [[end]] closes the round: queued agent-triggered wake-ups are dropped;
  wake-ups for a human message still run. Replies still in flight are posted but wake
  nobody while it is closed.
- Each agent runs at most once at a time and gets one chance to recheck new messages
  before publishing its reply.
- A failed run is recorded and not retried.
"""

from __future__ import annotations

import asyncio
import logging
from asyncio import sleep
from collections.abc import Coroutine
from dataclasses import dataclass, field, replace
from datetime import datetime
from random import uniform
from typing import Any
from zoneinfo import ZoneInfo

from ..adapters import Adapter, AdapterError, CliEvent, Delta, Final, build_adapter
from ..chat import ChatError, ChatService
from ..config import LoungeConfig, MemberConfig
from ..hub import Hub
from ..store import Message, Store
from .bubbles import split_bubbles
from .prompt import (
    SEND_MARKER,
    MarkerFilter,
    build_prompt,
    build_recheck_prompt,
    parse_reactions,
    parse_reply,
)
from .trace import RunTrace, TraceStep

log = logging.getLogger(__name__)

ROUND_KEY = "round_open"
QUIET_KEY = "quiet"
HUMAN = "human"
AGENT = "agent"
MANUAL = "manual"


@dataclass
class _PendingWake:
    trigger: str
    delay: asyncio.Task[None] | None = None


@dataclass
class _ActiveRun:
    quiet: bool
    trace: RunTrace = field(default_factory=RunTrace)
    sending: bool = False
    interruption: str | None = None
    wait: asyncio.Task[Final] | asyncio.Task[None] | None = None
    last_message: Message | None = None
    rechecked_through: int | None = None
    cost_usd: float | None = None

    def interrupt(self, reason: str) -> None:
        if self.interruption is None:
            self.interruption = reason
            if self.wait is not None:
                self.wait.cancel()

    def check_interruption(self) -> None:
        if self.interruption is not None:
            raise asyncio.CancelledError

    async def wait_for[T: (Final, None)](self, operation: Coroutine[Any, Any, T]) -> T:
        # Only generation and pacing waits can be cancelled. A database write may commit
        # even if its awaiting task is cancelled.
        task = asyncio.create_task(operation)
        self.wait = task
        try:
            return await task
        finally:
            self.wait = None


class WakeEngine:
    def __init__(
        self,
        config: LoungeConfig,
        store: Store,
        hub: Hub,
        chat: ChatService,
        adapters: dict[str, Adapter] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.hub = hub
        self.chat = chat
        self.adapters = adapters or {
            a.id: build_adapter(a.adapter) for a in config.agents if a.adapter is not None
        }
        self._pending: dict[str, _PendingWake] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._active: dict[str, _ActiveRun] = {}
        self._schedule_lock = asyncio.Lock()
        self._closing = False
        self._quiet = False
        self._tz = ZoneInfo(config.limits.timezone)

    # -- public ---------------------------------------------------------------

    async def load_room_state(self) -> None:
        self._quiet = await self.store.get_state(QUIET_KEY, "0") == "1"

    def room_view(self) -> dict[str, Any]:
        return {**self.config.room.model_dump(), "quiet": self._quiet}

    async def set_quiet(self, quiet: bool) -> None:
        async with self._schedule_lock:
            if quiet == self._quiet:
                return
            await self.store.set_state(QUIET_KEY, "1" if quiet else "0")
            self._quiet = quiet
            if quiet:
                for agent_id in list(self._pending):
                    self._drop_pending(agent_id)
                for run in self._active.values():
                    run.quiet = True
                    if run.sending:
                        run.interrupt("room muted")
            self.hub.broadcast({"type": "room.updated", "room": self.room_view()})

    async def stats_snapshot(self) -> dict[str, Any]:
        day = self._today()
        return {
            "limits": await self._limits_view(day),
            "agents": {a.id: await self.store.agent_stats(a.id, day) for a in self.config.agents},
        }

    async def wake(self, agent_id: str) -> None:
        async with self._schedule_lock:
            await self.store.set_state(ROUND_KEY, "1")
            self._schedule(agent_id, MANUAL)

    async def stop(self, agent_id: str) -> None:
        async with self._schedule_lock:
            self._drop_pending(agent_id)
            if run := self._active.get(agent_id):
                run.interrupt("stopped")

    async def on_message(self, message: Message) -> None:
        author = self.config.member(message.author)
        if author is None:
            return
        async with self._schedule_lock:
            if self._quiet or self._closing:
                return
            if author.kind == HUMAN:
                await self.store.set_state(ROUND_KEY, "1")
                for agent_id in self._targets(message, exclude=None):
                    self._schedule(agent_id, HUMAN)
                return

            # Runs that overlapped quiet stay quiet even when they finish after unmuting.
            run = self._active.get(author.id)
            if run is not None and (run.quiet or run.interruption is not None):
                return
            if message.meta.get("end"):
                await self.store.set_state(ROUND_KEY, "0")
                # A human spoke to everyone; one agent saying goodnight must not take the
                # others' chance to answer. Only agent-to-agent chatter is cut off.
                for agent_id, pending in list(self._pending.items()):
                    if pending.trigger == AGENT:
                        self._drop_pending(agent_id)
                return
            if await self.round_open():
                for agent_id in self._targets(message, exclude=author.id):
                    self._schedule(agent_id, AGENT)

    async def round_open(self) -> bool:
        return await self.store.get_state(ROUND_KEY, "1") == "1"

    async def idle(self) -> None:
        """Wait until no agent is running or queued (used by tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)

    async def close(self) -> None:
        async with self._schedule_lock:
            self._closing = True
            for agent_id in list(self._pending):
                self._drop_pending(agent_id)
            for run in self._active.values():
                run.interrupt("lounge shut down")
        await self.idle()

    # -- scheduling -----------------------------------------------------------

    def _targets(self, message: Message, exclude: str | None) -> list[str]:
        agents = [a.id for a in self.config.agents if a.id != exclude]
        mentioned = [a for a in message.meta.get("mentions", []) if a in agents]
        return mentioned or agents

    def _schedule(self, agent_id: str, trigger: str) -> None:
        if self._closing or agent_id not in self.adapters:
            return
        pending = self._pending.get(agent_id)
        if pending is None:
            self._pending[agent_id] = _PendingWake(trigger)
        elif trigger == MANUAL:
            pending.trigger = MANUAL
            if pending.delay is not None:
                pending.delay.cancel()
        elif pending.trigger == AGENT:
            # Give human triggers priority over budget-limited agent triggers.
            pending.trigger = trigger
        if agent_id not in self._tasks:
            self._tasks[agent_id] = asyncio.create_task(
                self._drain(agent_id), name=f"wake:{agent_id}"
            )

    async def _drain(self, agent_id: str) -> None:
        agent = self.config.member(agent_id)
        assert agent is not None
        try:
            while (pending := self._pending.get(agent_id)) is not None:
                try:
                    await self._wake(agent, pending)
                except Exception:  # noqa: BLE001 - keep the engine alive for the next message
                    log.exception("wake-up of %s crashed", agent_id)
        finally:
            self._tasks.pop(agent_id)

    def _drop_pending(self, agent_id: str) -> None:
        pending = self._pending.pop(agent_id, None)
        if pending is not None and pending.delay is not None:
            pending.delay.cancel()

    # -- one wake-up ----------------------------------------------------------

    def _today(self) -> str:
        return datetime.now(self._tz).date().isoformat()

    async def _limits_view(self, day: str) -> dict[str, int]:
        return {
            "turns_per_day": self.config.limits.agent_turns_per_day,
            "turns_used_today": await self.store.agent_turns_on(day, include_running=False),
        }

    async def _batch(self, agent_id: str, manual: bool) -> tuple[list[Message], int | None]:
        cursor = await self.store.get_cursor(agent_id)
        page = self.config.limits.history_page_size
        if cursor is None:
            # First wake-up: give the agent the latest page as context.
            batch = await self.store.messages_before(None, page)
        else:
            batch = await self.store.messages_after(cursor)
        upto = batch[-1].id if batch else cursor
        messages = [m for m in batch if m.author != agent_id]
        if manual and not messages and cursor is not None:
            # Only revisit already-seen history; messages arriving now belong to the next batch.
            recent = await self.store.messages_before(cursor + 1, page)
            messages = [m for m in recent if m.author != agent_id]
        return messages, upto

    async def _wake(self, agent: MemberConfig, pending: _PendingWake) -> None:
        minimum, maximum = self.config.limits.wake_delay_seconds
        if pending.trigger != MANUAL and maximum > 0:
            pending.delay = asyncio.create_task(sleep(uniform(minimum, maximum)))
            # Stopping the timer must leave the drain alive for a manual or later wake.
            await asyncio.gather(pending.delay, return_exceptions=True)

        turns_left: int | None = None
        async with self._schedule_lock:
            # A cancelled batch may already have been replaced by a new one.
            if self._pending.get(agent.id) is not pending:
                return
            del self._pending[agent.id]
            if pending.delay is not None and not pending.delay.cancelled():
                pending.delay.result()
            queued = pending.trigger
            messages, upto = await self._batch(agent.id, manual=queued == MANUAL)
            if not messages and queued != MANUAL:
                return
            day = self._today()
            trigger = HUMAN if queued == MANUAL else queued
            if trigger == AGENT:
                if not await self.round_open():
                    return
                used = await self.store.agent_turns_on(day)
                cap = self.config.limits.agent_turns_per_day
                if used >= cap:
                    log.info("daily agent turn limit (%d) reached; not waking %s", cap, agent.id)
                    return
                turns_left = cap - used - 1
            run_id = await self.store.start_run(agent.id, trigger, day)
            self._active[agent.id] = _ActiveRun(quiet=self._quiet)

        await self._run(agent, run_id, trigger, messages, upto, turns_left)

    async def _run(
        self,
        agent: MemberConfig,
        run_id: int,
        trigger: str,
        messages: list[Message],
        upto: int | None,
        turns_left: int | None,
    ) -> None:
        run = self._active[agent.id]
        self.hub.set_typing(agent.id, True)
        self.hub.set_activity(agent.id, "thinking")
        counts_as_turn = False
        status = "error"
        error = None
        seen = None
        timeout = agent.adapter.timeout_seconds if agent.adapter else 300
        try:
            deadline = asyncio.get_running_loop().time() + timeout
            persona = self._read_persona(agent)
            prompt = build_prompt(self.config, agent, messages, persona, turns_left)
            draft = await self._generate(agent, run_id, run, "generate", prompt, deadline)
            incoming = await self.store.messages_after(upto or 0)
            incoming = [message for message in incoming if message.author != agent.id]
            text = draft
            if incoming:
                run.check_interruption()
                run.rechecked_through = incoming[-1].id
                prompt = build_recheck_prompt(self.config, incoming, draft)
                decision = await self._generate(agent, run_id, run, "recheck", prompt, deadline)
                if decision.strip() != SEND_MARKER:
                    text = decision
                    messages = incoming

            run.check_interruption()
            with run.trace.step("deliver") as step:
                await self.store.save_run_trace(run_id, run.trace.dump())
                counts_as_turn = await self._respond(agent, run_id, run, messages, text, step)
            status = "ok" if run.last_message else "pass"
            seen = run.rechecked_through or upto
        except TimeoutError:
            status, error = "timeout", f"no reply within {timeout}s"
        except asyncio.CancelledError:
            if run.interruption == "stopped":
                status = "stopped"
                seen = upto
            else:
                status, error = "interrupted", run.interruption or "lounge shut down"
        except Exception as exc:  # noqa: BLE001 - record failed runs and discard their drafts
            error = run.trace.error_text(str(exc))
            if not isinstance(exc, AdapterError):
                log.exception("reply processing for %s failed", agent.id)
        if error is not None:
            log.warning("wake-up of %s failed (%s): %s", agent.id, status, error)
        counts_as_turn = counts_as_turn or run.last_message is not None
        try:
            await self.store.finish_run(
                run_id,
                status,
                message_id=run.last_message.id if run.last_message else None,
                cost_usd=run.cost_usd,
                error=error,
                counts_as_turn=counts_as_turn,
                seen_through=run.rechecked_through or (upto if run.last_message else seen),
                trace=run.trace.dump(finished=True),
            )
            if status != "ok":
                self._discard(agent.id, run_id, reason="stopped" if status == "stopped" else None)
        finally:
            del self._active[agent.id]
            self.hub.set_typing(agent.id, False)
            self.hub.set_activity(agent.id, None)

        day = self._today()
        stats = await self.store.agent_stats(agent.id, day)
        self.hub.broadcast({"type": "agent.stats", "member_id": agent.id, "stats": stats})
        if trigger == AGENT and counts_as_turn:
            async with self._schedule_lock:
                self.hub.broadcast({"type": "limits", "limits": await self._limits_view(day)})

    async def _respond(
        self,
        agent: MemberConfig,
        run_id: int,
        run: _ActiveRun,
        messages: list[Message],
        text: str,
        step: TraceStep,
    ) -> bool:
        text, reactions = parse_reactions(text)
        body, ended = parse_reply(text)
        bubbles = [self.chat.validate_body(bubble) for bubble in split_bubbles(body)]
        for target, emoji in reactions:
            run.check_interruption()
            if target is None:
                if not messages:
                    continue
                target = messages[-1].id
            try:
                await self.chat.react(agent.id, target, emoji)
            except ChatError:
                continue  # Invalid emoji and missing targets are quiet no-ops for agents.
            step.event({"type": "reaction", "message_id": target, "emoji": emoji})
        run.check_interruption()
        if bubbles:
            await self._post_bubbles(agent.id, run_id, run, bubbles, ended, step)
        return bool(bubbles) or not reactions

    async def _post_bubbles(
        self,
        agent_id: str,
        run_id: int,
        run: _ActiveRun,
        bubbles: list[str],
        ended: bool,
        step: TraceStep,
    ) -> None:
        mentions: set[str] = set()
        run.sending = True
        for index, bubble in enumerate(bubbles):
            if index:
                self.hub.set_activity(agent_id, "typing")
                delay = min(6, max(1, 0.8 + 0.12 * len(bubble)))
                await run.wait_for(sleep(delay))
            run.check_interruption()
            last = index == len(bubbles) - 1
            if last:
                self.hub.set_typing(agent_id, False)
            self.hub.set_activity(agent_id, None)
            message = await self.chat.post(
                agent_id,
                bubble,
                meta={"end": True} if last and ended else None,
                extra_event={"run_id": run_id},
                notify_listeners=False,
            )
            run.last_message = message
            step.event({"type": "message", "message_id": message.id})
            mentions.update(message.meta.get("mentions", []))
        run.sending = False
        await self.chat.notify_listeners(
            replace(message, meta={**message.meta, "mentions": sorted(mentions)})
        )

    async def _generate(
        self,
        agent: MemberConfig,
        run_id: int,
        run: _ActiveRun,
        name: str,
        prompt: str,
        deadline: float,
    ) -> str:
        self.hub.set_activity(agent.id, "thinking")
        with run.trace.step(name, prompt) as step:
            await self.store.save_run_trace(run_id, run.trace.dump())
            run.check_interruption()
            try:
                final = await run.wait_for(self._stream(agent.id, prompt, deadline, step))
                if final.cost_is_cumulative:
                    step.cumulative_cost_usd = final.cost_usd
                else:
                    step.data["cost_usd"] = final.cost_usd
                return final.text
            finally:
                if (total := step.cumulative_cost_usd) is not None:
                    step.data["reported_total_cost_usd"] = total
                    session_id = step.session_id or getattr(agent.adapter, "session_id", None)
                    if session_id is not None:
                        step.data["cost_usd"] = await self.store.claude_cost_delta(
                            session_id, total
                        )
                if (cost := step.data["cost_usd"]) is not None:
                    run.cost_usd = round((run.cost_usd or 0) + cost, 6)

    async def _stream(self, agent_id: str, prompt: str, deadline: float, step: TraceStep) -> Final:
        final = None
        markers = MarkerFilter()
        started = False
        async with asyncio.timeout_at(deadline):
            async for event in self.adapters[agent_id].run(prompt):
                if isinstance(event, Delta):
                    if not started and markers.feed(event.text).strip():
                        started = True
                        self.hub.set_activity(agent_id, "typing")
                elif isinstance(event, CliEvent):
                    step.event(event.data)
                    if event.usage is not None:
                        step.data["usage"] = event.usage
                    if event.cumulative_cost_usd is not None:
                        step.cumulative_cost_usd = event.cumulative_cost_usd
                        step.session_id = event.session_id
                else:
                    final = event
        if final is None:
            raise AdapterError("adapter finished without a reply")
        return final

    def _discard(self, agent_id: str, run_id: int, *, reason: str | None = None) -> None:
        event = {"type": "message.discarded", "run_id": run_id, "author": agent_id}
        if reason is not None:
            event["reason"] = reason
        self.hub.broadcast(event)

    def _read_persona(self, agent: MemberConfig) -> str | None:
        if agent.persona_file is None:
            return None
        try:
            return agent.persona_file.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("cannot read persona for %s: %s", agent.id, exc)
            return None
