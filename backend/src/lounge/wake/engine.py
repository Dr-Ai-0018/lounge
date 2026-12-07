"""Decide who to wake, wake them one at a time per agent, and keep the brakes on.

Rules (see guide/agents.md for the user-facing version):

- A human message opens a round and wakes every agent, or only the agents it @mentions.
- An agent message wakes the other agents (or the ones it @mentions) while the round is
  open, counted against the daily agent-to-agent turn limit. Nobody wakes themselves.
- Automatic wake-ups wait independently before collecting messages and running.
- A reply ending with [[end]] closes the round: queued agent-triggered and waiting automatic
  wake-ups are dropped. Replies still in flight are posted but wake nobody while it is closed.
- Each agent runs at most once at a time. Messages that arrive meanwhile are delivered
  together on its next run.
- A failed run is recorded and not retried; its messages stay unread and ride along with
  the next wake-up.
"""

from __future__ import annotations

import asyncio
import logging
from asyncio import sleep
from dataclasses import dataclass
from datetime import datetime
from random import uniform
from typing import Any
from zoneinfo import ZoneInfo

from ..adapters import Adapter, AdapterError, Delta, Final, build_adapter
from ..chat import ChatError, ChatService
from ..config import LoungeConfig, MemberConfig
from ..hub import Hub
from ..store import Message, Store
from .prompt import MarkerFilter, build_prompt, parse_reactions, parse_reply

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
        self._streams: dict[str, asyncio.Task[tuple[str, Final]]] = {}
        self._schedule_lock = asyncio.Lock()
        self._closing = False
        self._quiet = False
        self._quiet_replies: dict[str, bool] = {}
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
                for agent_id in self._quiet_replies:
                    self._quiet_replies[agent_id] = True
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
            self._cancel_stream(agent_id, "stopped")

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
            if self._quiet_replies.get(author.id, False):
                return
            if message.meta.get("end"):
                await self.store.set_state(ROUND_KEY, "0")
                for agent_id, pending in list(self._pending.items()):
                    if pending.trigger == AGENT or (
                        pending.trigger == HUMAN and pending.delay is not None
                    ):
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
            for agent_id in self._streams:
                self._cancel_stream(agent_id, "interrupted")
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

    def _cancel_stream(self, agent_id: str, status: str) -> None:
        stream = self._streams.get(agent_id)
        if stream is not None and not stream.cancelling():
            stream.cancel(status)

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
        upto = batch[-1].id if batch else None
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
            self._quiet_replies[agent.id] = self._quiet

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
        self.hub.set_typing(agent.id, True)
        self.hub.set_activity(agent.id, "thinking")
        counts_as_turn = False
        timeout = agent.adapter.timeout_seconds if agent.adapter else 300
        try:
            persona = self._read_persona(agent)
            prompt = build_prompt(self.config, agent, messages, persona, turns_left)
            stream = asyncio.create_task(self._stream(agent.id, run_id, prompt, timeout))
            self._streams[agent.id] = stream
            try:
                text, final = await stream
            finally:
                del self._streams[agent.id]
            # Keep cancellation away from the writes that publish the reply.
            counts_as_turn = await self._respond(agent, run_id, messages, upto, text, final)
        except TimeoutError:
            await self._fail(agent.id, run_id, "timeout", f"no reply within {timeout}s")
        except asyncio.CancelledError as exc:
            if exc.args == ("stopped",):
                await self.store.finish_run(
                    run_id, "stopped", counts_as_turn=False, seen_through=upto
                )
                self._discard(agent.id, run_id, reason="stopped")
            else:
                await self._fail(agent.id, run_id, "interrupted", "lounge shut down")
        except Exception as exc:  # noqa: BLE001 - record failed runs and discard their drafts
            await self._fail(agent.id, run_id, "error", str(exc))
            if not isinstance(exc, AdapterError):
                log.exception("reply processing for %s failed", agent.id)
        finally:
            del self._quiet_replies[agent.id]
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
        messages: list[Message],
        upto: int | None,
        text: str,
        final: Final,
    ) -> bool:
        # Preserve the legacy typing event order: idle before the final message is posted.
        self.hub.set_typing(agent.id, False)
        cost = await self._run_cost(agent.id, final)
        text, reactions = parse_reactions(text)
        body, ended = parse_reply(text)
        for target, emoji in reactions:
            if target is None:
                if not messages:
                    continue
                target = messages[-1].id
            try:
                await self.chat.react(agent.id, target, emoji)
            except ChatError:
                continue  # Invalid emoji and missing targets are quiet no-ops for agents.
        if upto is not None:
            await self.store.set_cursor(agent.id, upto)
        if not body:
            await self.store.finish_run(run_id, "pass", cost_usd=cost, counts_as_turn=not reactions)
            self._discard(agent.id, run_id)
            return not reactions
        message = await self.chat.post(
            agent.id,
            body,
            meta={"end": True} if ended else None,
            extra_event={"run_id": run_id},
        )
        await self.store.finish_run(run_id, "ok", message_id=message.id, cost_usd=cost)
        return True

    async def _run_cost(self, agent_id: str, final: Final) -> float | None:
        if final.cost_usd is None or not final.cost_is_cumulative:
            return final.cost_usd
        key = f"cost_total:{agent_id}"
        previous = await self.store.get_state(key)
        await self.store.set_state(key, repr(final.cost_usd))
        if previous is None:
            return None  # no baseline yet; the first total includes the session's history
        delta = final.cost_usd - float(previous)
        return round(delta, 6) if delta >= 0 else None

    async def _stream(
        self, agent_id: str, run_id: int, prompt: str, timeout_seconds: float
    ) -> tuple[str, Final]:
        final: Final | None = None
        shown = MarkerFilter()
        started = False
        async with asyncio.timeout(timeout_seconds):
            async for event in self.adapters[agent_id].run(prompt):
                if isinstance(event, Delta):
                    text = shown.feed(event.text)
                    if not started:
                        text = text.lstrip()
                    if text:
                        started = True
                        self.hub.set_activity(agent_id, "typing")
                        self.hub.broadcast(
                            {
                                "type": "message.delta",
                                "run_id": run_id,
                                "author": agent_id,
                                "text": text,
                            }
                        )
                else:
                    final = event
        if final is None:
            raise AdapterError("adapter finished without a reply")
        return final.text, final

    async def _fail(self, agent_id: str, run_id: int, status: str, error: str) -> None:
        log.warning("wake-up of %s failed (%s): %s", agent_id, status, error)
        await self.store.finish_run(run_id, status, error=error, counts_as_turn=False)
        self._discard(agent_id, run_id)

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
