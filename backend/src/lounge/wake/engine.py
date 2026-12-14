"""Decide who to wake, wake them one at a time per agent, and keep the brakes on.

Rules (see guide/agents.md for the user-facing version):

- A human message opens a round and wakes every agent, or only the agents it @mentions.
- A complete agent reply wakes the other agents (or the ones it @mentions) while the round
  is open, counted against the daily agent-to-agent turn limit. Nobody wakes themselves.
- Message-triggered wake-ups wait independently before collecting messages and running.
- Scheduled mornings and private reminders can wake an agent, even with no unread messages.
- A reply ending with [[end]] closes the round: queued agent-triggered wake-ups are dropped;
  wake-ups for a human message still run. Replies still in flight are posted but wake
  nobody while it is closed.
- Each agent runs at most once at a time and gets one chance to recheck new messages
  before publishing its reply.
- A failed run is recorded and not retried.
"""

from __future__ import annotations

import asyncio
import json
import logging
from asyncio import sleep
from collections.abc import Coroutine
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from random import Random, uniform
from typing import Any
from zoneinfo import ZoneInfo

from ..adapters import Adapter, AdapterError, CliEvent, Delta, Final, SessionAdapter, build_adapter
from ..adapters.claude_cli import ClaudeCliAdapter
from ..chat import ChatError, ChatService
from ..config import SKIM_RECENT_MESSAGES, LoungeConfig, MemberConfig
from ..hub import Hub
from ..members import Members
from ..store import Message, Store, UnreadBatch
from .bubbles import split_bubbles
from .initiative import Initiative, drift_gap_minutes, parse_later
from .keepalive import refresh_cache
from .memory import MemoryError_, read_persona_file
from .prompt import (
    SEND_MARKER,
    SLEEP_MARKER,
    MarkerFilter,
    build_look_prompt,
    build_prompt,
    build_recheck_prompt,
    parse_look,
    parse_reactions,
    parse_reply,
    parse_reply_target,
    parse_status,
)
from .rhythm import MemorySnapshot, SessionMemory
from .schedule import DailySchedule, Morning
from .schedule_jitter import JitteredSchedule
from .trace import RunTrace, TraceStep

log = logging.getLogger(__name__)

ROUND_KEY = "round_open"
QUIET_KEY = "quiet"
HUMAN = "human"
AGENT = "agent"
SELF = "self"
MANUAL = "manual"


def _split_memory_reply(text: str) -> tuple[str, str] | None:
    text = text.lstrip()
    if not text.startswith("{"):
        return None
    try:
        _, end = json.JSONDecoder().raw_decode(text)
    except (ValueError, RecursionError):
        return None
    return text[:end], text[end:]


@dataclass
class _PendingWake:
    trigger: str
    delay: asyncio.Task[None] | None = None
    new_session: bool = False


@dataclass
class _ActiveRun:
    quiet: bool
    woke_at: datetime
    initiative: Initiative = field(default_factory=Initiative)
    opens_round: bool = False
    rest_notice: str | None = None
    trace: RunTrace = field(default_factory=RunTrace)
    sending: bool = False
    interruption: str | None = None
    wait: asyncio.Task[Final] | asyncio.Task[None] | None = None
    last_message: Message | None = None
    cost_usd: float | None = None
    new_session: bool = False
    session_id: str | None = None
    bedtime_rotation: bool = False
    day: str | None = None
    idle_minutes: int | None = None
    visible_message_ids: set[int] = field(default_factory=set)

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
        *,
        keepalive_rng: Random | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.hub = hub
        self.chat = chat
        self.members = Members(config.server.data_dir, store, hub)
        self.adapters = adapters or {
            a.id: build_adapter(a.adapter) for a in config.agents if a.adapter is not None
        }
        self._pending: dict[str, _PendingWake] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._active: dict[str, _ActiveRun] = {}
        self._memory = SessionMemory(config, store, self._now)
        self._session_locks = {agent.id: asyncio.Lock() for agent in config.agents}
        self._keepalives: dict[str, asyncio.Task[None]] = {}
        self._keepalive_rng = keepalive_rng if keepalive_rng is not None else Random()
        self._refreshing: set[str] = set()
        self._bedtime_tasks: dict[str, tuple[date, asyncio.Task[None]]] = {}
        self._consolidations: set[asyncio.Task[str]] = set()
        self._schedule_lock = asyncio.Lock()
        self._closing = False
        self._quiet = False
        self._tz = ZoneInfo(config.limits.timezone)
        self._schedules: dict[str, DailySchedule] = {}
        self._jittered: dict[str, JitteredSchedule] = {}
        for agent in config.agents:
            schedule = agent.schedule
            if schedule.online is None:
                continue
            if schedule.drowsy_jitter_minutes or schedule.wake_jitter_minutes:
                jittered = JitteredSchedule(
                    schedule.online,
                    schedule.bedtime,
                    schedule.drowsy_jitter_minutes,
                    schedule.wake_jitter_minutes,
                    self._tz,
                )
                self._jittered[agent.id] = jittered
                self._schedules[agent.id] = jittered
            else:
                self._schedules[agent.id] = DailySchedule(schedule.online, schedule.bedtime)
        self._chosen_bedtimes: dict[str, datetime] = {}
        self._published_schedule: dict[str, dict[str, bool | str | None]] | None = None
        self._schedule_task: asyncio.Task[None] | None = None

    # -- public ---------------------------------------------------------------

    async def load_room_state(self) -> None:
        await self.members.load(self.config.members)
        self._quiet = await self.store.get_state(QUIET_KEY, "0") == "1"
        for agent_id, schedule in self._schedules.items():
            if schedule.bedtime and (stamp := await self.store.get_state(f"asleep:{agent_id}")):
                self._chosen_bedtimes[agent_id] = datetime.fromisoformat(stamp)
        if self.config.agents:
            now = self._now()
            await self._prepare_schedules(now)
            self._published_schedule = self.schedule_view(now)
            self._schedule_task = asyncio.create_task(self._watch_schedules(), name="schedules")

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
            if not quiet:
                await self._release_deferred(self._now())

    async def stats_snapshot(self) -> dict[str, Any]:
        day = self._today()
        limits = await self._limits_view(day)
        agents = {a.id: await self.store.agent_stats(a.id, day) for a in self.config.agents}
        async with self._schedule_lock:
            now = self._now()
            await self._prepare_schedules(now)
            schedule = self.schedule_view(now)
        return {
            "limits": limits,
            "agents": agents,
            "schedule": schedule,
        }

    async def wake(self, agent_id: str, *, new_session: bool = False) -> None:
        if new_session and not isinstance(self.adapters.get(agent_id), SessionAdapter):
            raise AdapterError("this adapter does not support sessions")
        async with self._schedule_lock:
            await self.store.set_state(ROUND_KEY, "1")
            self._schedule(agent_id, MANUAL, new_session=new_session)

    async def stop(self, agent_id: str) -> None:
        async with self._schedule_lock:
            self._drop_pending(agent_id)
            if agent_id in self._schedules:
                await self.store.set_state(f"deferred:{agent_id}", "")
            if run := self._active.get(agent_id):
                run.interrupt("stopped")

    async def on_message(self, message: Message) -> None:
        author = self.config.member(message.author)
        if author is None:
            return
        async with self._schedule_lock:
            if self._closing:
                return
            await self._prepare_schedules(self._now())
            if author.kind == HUMAN:
                if not self._quiet:
                    await self.store.set_state(ROUND_KEY, "1")
                for agent_id in self._targets(message, exclude=None):
                    await self._offer(agent_id, HUMAN)
                return
            if self._quiet:
                return

            # Runs that overlapped quiet stay quiet even when they finish after unmuting.
            run = self._active.get(author.id)
            if run is not None and (run.quiet or run.interruption is not None):
                return
            if message.meta.get("end"):
                await self.store.set_state(ROUND_KEY, "0")
                for active in self._active.values():
                    active.opens_round = False
                # A human spoke to everyone; one agent saying goodnight must not take the
                # others' chance to answer. Only agent-to-agent chatter is cut off.
                for agent_id, pending in list(self._pending.items()):
                    if pending.trigger == AGENT:
                        self._drop_pending(agent_id)
                for agent_id in self._schedules:
                    if await self.store.get_state(f"deferred:{agent_id}") == AGENT:
                        await self.store.set_state(f"deferred:{agent_id}", "")
                return
            if run is not None and run.opens_round:
                await self.store.set_state(ROUND_KEY, "1")
            if await self.round_open():
                for agent_id in self._targets(message, exclude=author.id):
                    await self._offer(agent_id, AGENT)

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
            keepalives = list(self._keepalives.items())
            for agent_id, task in keepalives:
                if agent_id not in self._refreshing:
                    task.cancel()
        await self.idle()
        if self._schedule_task is not None:
            self._schedule_task.cancel()
            await asyncio.gather(self._schedule_task, return_exceptions=True)
        await asyncio.gather(
            *(task for _, task in keepalives),
            *(task for _, task in self._bedtime_tasks.values()),
            return_exceptions=True,
        )
        await asyncio.gather(*self._consolidations, return_exceptions=True)

    async def consolidate(self, agent: MemberConfig, day: date) -> str:
        if self._closing or not agent.rhythm.consolidate:
            raise MemoryError_("consolidation is disabled")
        today = date.fromisoformat(self._today())
        if day not in (today, today - timedelta(days=1)):
            raise MemoryError_("choose today or yesterday in the room timezone")
        if agent.rhythm.session == "idle" and day != today:
            raise MemoryError_("choose today to consolidate the current idle session")
        task = asyncio.create_task(self._consolidate(agent, day), name=f"consolidate:{agent.id}")
        self._consolidations.add(task)
        task.add_done_callback(self._consolidation_done)
        return await asyncio.shield(task)

    def _consolidation_done(self, task: asyncio.Task[str]) -> None:
        self._consolidations.discard(task)
        # Retrieve exceptions even if the initiating HTTP request disconnected.
        if not task.cancelled():
            task.exception()

    async def _consolidate(self, agent: MemberConfig, day: date) -> str:
        async with self._session_locks[agent.id]:
            adapter = self.adapters[agent.id]
            assert isinstance(adapter, SessionAdapter)
            return await self._memory.consolidate(agent, day, adapter)

    def _queue_bedtime(self, agent: MemberConfig, asleep_at: datetime) -> None:
        if self._closing or agent.rhythm.session != "idle" or not agent.rhythm.consolidate:
            return
        day = asleep_at.date()
        previous = self._bedtime_tasks.get(agent.id)
        if previous is not None and (previous[0] == day or not previous[1].done()):
            return
        task = asyncio.create_task(
            self._consolidate_bedtime(agent, day), name=f"bedtime:{agent.id}"
        )
        self._bedtime_tasks[agent.id] = (day, task)

    async def _consolidate_bedtime(self, agent: MemberConfig, day: date) -> None:
        async with self._session_locks[agent.id]:
            try:
                if await self.store.claim_idle_bedtime(agent.id, day.isoformat()):
                    adapter = self.adapters[agent.id]
                    assert isinstance(adapter, SessionAdapter)
                    await self._memory.consolidate(agent, day, adapter)
            except Exception:  # noqa: BLE001 - an unsuccessful memory update never prevents sleep
                log.exception("bedtime consolidation for %s failed", agent.id)

    # -- scheduling -----------------------------------------------------------

    def _now(self) -> datetime:
        return datetime.now(self._tz)

    async def _prepare_schedules(self, now: datetime) -> None:
        for agent_id, schedule in self._jittered.items():
            await schedule.prepare(self.store, agent_id, now.date())

    def _online(self, agent_id: str, now: datetime) -> bool:
        schedule = self._schedules.get(agent_id)
        return schedule is None or schedule.online(now, self._chosen_bedtimes.get(agent_id))

    def _asleep_at(self, agent_id: str, now: datetime) -> datetime | None:
        schedule = self._schedules.get(agent_id)
        return schedule.asleep_at(now, self._chosen_bedtimes.get(agent_id)) if schedule else None

    def schedule_view(self, now: datetime) -> dict[str, dict[str, bool | str | None]]:
        result = {}
        for member in self.config.members:
            agent_id = member.id
            schedule = self._schedules.get(agent_id)
            chosen_at = self._chosen_bedtimes.get(agent_id)
            entry: dict[str, bool | str | None] = {"online": True, "next_online_at": None}
            if schedule and not schedule.online(now, chosen_at):
                entry["online"] = False
                entry["next_online_at"] = schedule.next_online(now, chosen_at).isoformat()
                if (asleep_at := schedule.asleep_at(now, chosen_at)) is not None:
                    entry["asleep_at"] = asleep_at.isoformat()
            elif schedule and (next_rest := schedule.next_rest(now)) is not None:
                entry["next_rest_at"] = next_rest.isoformat()
            result[agent_id] = entry
        return result

    def _publish_schedule(self, now: datetime) -> None:
        current = self.schedule_view(now)
        if current != self._published_schedule:
            self._published_schedule = current
            self.hub.broadcast({"type": "schedule.updated", "schedule": current})

    async def _offer(self, agent_id: str, trigger: str) -> None:
        if not self._online(agent_id, self._now()):
            await self._defer(agent_id, trigger)
        elif not self._quiet:
            self._schedule(agent_id, trigger)

    async def _defer(self, agent_id: str, trigger: str) -> None:
        key = f"deferred:{agent_id}"
        if trigger == HUMAN or await self.store.get_state(key) != HUMAN:
            await self.store.set_state(key, trigger)

    async def _release_deferred(self, now: datetime) -> None:
        if self._quiet or self._closing:
            return
        await self._prepare_schedules(now)
        for agent_id in self.adapters:
            if not self._online(agent_id, now) or agent_id in self._pending:
                continue
            trigger = (
                await self.store.get_state(f"deferred:{agent_id}")
                if agent_id in self._schedules
                else None
            )
            if trigger == HUMAN:
                self._schedule(agent_id, HUMAN)
                continue
            if trigger == AGENT and await self.round_open():
                used = await self.store.agent_turns_on(now.date().isoformat())
                if used < self.config.limits.agent_turns_per_day:
                    self._schedule(agent_id, AGENT)
                    continue
            initiative = await self._initiative(agent_id, now)
            if await self._can_start_self(agent_id, now, initiative):
                self._schedule(agent_id, SELF)

    async def _watch_schedules(self) -> None:
        while not self._closing:
            async with self._schedule_lock:
                now = self._now()
                next_reminder = None
                try:
                    await self._prepare_schedules(now)
                    self._publish_schedule(now)
                    for agent in self.config.agents:
                        if (asleep_at := self._asleep_at(agent.id, now)) is not None:
                            self._queue_bedtime(agent, asleep_at)
                    await self._release_deferred(now)
                    if not self._quiet:
                        next_reminder = await self.store.next_reminder_at(now)
                except Exception:  # noqa: BLE001 - try again on the next clock tick
                    log.exception("could not check scheduled wake-ups")
            stamp = now.astimezone(UTC)
            next_tick = stamp.replace(second=0, microsecond=0) + timedelta(minutes=1)
            if next_reminder is not None:
                next_tick = min(next_tick, next_reminder)
            await sleep(max(0, (next_tick - self._now().astimezone(UTC)).total_seconds()))

    def _schedule_keepalive(self, agent: MemberConfig) -> None:
        adapter = self.adapters[agent.id]
        if (
            not self._closing
            and agent.rhythm.keepalive_minutes is not None
            and isinstance(adapter, ClaudeCliAdapter)
            and self._online(agent.id, self._now())
        ):
            self._keepalives[agent.id] = asyncio.create_task(
                self._keepalive(agent, adapter), name=f"keepalive:{agent.id}"
            )

    async def _keepalive(self, agent: MemberConfig, adapter: ClaudeCliAdapter) -> None:
        rhythm = agent.rhythm
        assert rhythm.keepalive_minutes is not None
        try:
            for _ in range(rhythm.keepalive_max):
                if not self._online(agent.id, self._now()):
                    return
                interval = rhythm.keepalive_minutes
                if self._keepalive_rng.random() < rhythm.keepalive_early_chance:
                    interval = rhythm.keepalive_early_minutes
                await sleep(self._keepalive_rng.randint(*interval) * 60)
                async with self._session_locks[agent.id]:
                    async with self._schedule_lock:
                        now = self._now()
                        await self._prepare_schedules(now)
                        if self._closing or not self._online(agent.id, self._now()):
                            return
                    session = await self.store.agent_session(agent.id)
                    session_id = session[0] if session else adapter.config.session_id
                    if session_id is None or self._closing:
                        return
                    self._refreshing.add(agent.id)
                    try:
                        await refresh_cache(
                            self.store, adapter, agent.id, session_id, self._today()
                        )
                    finally:
                        self._refreshing.discard(agent.id)
                    if self._closing:
                        return
                    stats = await self.store.agent_stats(agent.id, self._today())
                    self.hub.broadcast(
                        {"type": "agent.stats", "member_id": agent.id, "stats": stats}
                    )
        except Exception:  # noqa: BLE001 - timer failures must not disrupt ordinary wakes
            log.exception("keepalive timer for %s failed", agent.id)
        finally:
            if self._keepalives.get(agent.id) is asyncio.current_task():
                del self._keepalives[agent.id]

    def _targets(self, message: Message, exclude: str | None) -> list[str]:
        agents = [a.id for a in self.config.agents if a.id != exclude]
        mentioned = [a for a in message.meta.get("mentions", []) if a in agents]
        return mentioned or agents

    def _schedule(self, agent_id: str, trigger: str, *, new_session: bool = False) -> None:
        if self._closing or agent_id not in self.adapters:
            return
        pending = self._pending.get(agent_id)
        if pending is None:
            self._pending[agent_id] = _PendingWake(trigger, new_session=new_session)
        elif trigger == MANUAL:
            pending.trigger = MANUAL
            pending.new_session |= new_session
            if pending.delay is not None:
                pending.delay.cancel()
        elif trigger == HUMAN or (pending.trigger == SELF and trigger == AGENT):
            # A regular wake can carry the notices without spending initiative budget.
            if pending.trigger == MANUAL:
                return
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
        return self._now().date().isoformat()

    async def _limits_view(self, day: str) -> dict[str, int]:
        return {
            "turns_per_day": self.config.limits.agent_turns_per_day,
            "turns_used_today": await self.store.agent_turns_on(day, include_running=False),
        }

    async def _unread(
        self,
        agent_id: str,
        after_id: int | None,
        *,
        first_page: int | None = None,
        morning: Morning | None = None,
    ) -> UnreadBatch:
        return await self.store.unread_batch(
            agent_id,
            after_id,
            limit=self.config.limits.unread_message_limit,
            first_page=first_page or self.config.limits.history_page_size,
            overnight=(morning.slept_at, morning.woke_at) if morning else None,
        )

    async def _batch(
        self, agent: MemberConfig, manual: bool, morning: Morning | None
    ) -> UnreadBatch:
        cursor = await self.store.get_cursor(agent.id)
        page = self.config.limits.history_page_size
        if agent.rhythm.session == "idle":
            page = max(page, SKIM_RECENT_MESSAGES)
        batch = await self._unread(agent.id, cursor, first_page=page, morning=morning)
        if manual and not batch.messages and cursor is not None:
            # Only revisit already-seen history; messages arriving now belong to the next batch.
            recent = await self.store.messages_before(cursor + 1, page)
            return replace(batch, messages=[m for m in recent if m.author != agent.id])
        return batch

    async def _wake(self, agent: MemberConfig, pending: _PendingWake) -> None:
        minimum, maximum = self.config.limits.wake_delay_seconds
        if pending.trigger in (HUMAN, AGENT) and maximum > 0:
            pending.delay = asyncio.create_task(sleep(uniform(minimum, maximum)))
            # Stopping the timer must leave the drain alive for a manual or later wake.
            await asyncio.gather(pending.delay, return_exceptions=True)

        async with self._session_locks[agent.id]:
            await self._wake_locked(agent, pending)

    async def _wake_locked(self, agent: MemberConfig, pending: _PendingWake) -> None:
        turns_left: int | None = None
        async with self._schedule_lock:
            # A cancelled batch may already have been replaced by a new one.
            if self._pending.get(agent.id) is not pending:
                return
            del self._pending[agent.id]
            if pending.delay is not None and not pending.delay.cancelled():
                pending.delay.result()
            queued = pending.trigger
            await self._prepare_schedules(self._now())
            now = self._now()
            online = self._online(agent.id, now)
            if not online and queued != MANUAL:
                if queued != SELF:
                    await self._defer(agent.id, queued)
                return
            deferred_key = f"deferred:{agent.id}" if agent.id in self._schedules else None
            deferred = await self.store.get_state(deferred_key) if deferred_key else None
            if queued in (AGENT, SELF) and deferred == HUMAN:
                queued = HUMAN
            revisit = queued == MANUAL and agent.rhythm.session != "daily"
            initiative = (
                await self._initiative(agent.id, now)
                if online and not self._quiet
                else Initiative()
            )
            batch = await self._batch(agent, manual=revisit, morning=initiative.morning)
            woke_at = self._now()
            during_rest = not self._online(agent.id, woke_at)
            rest_notice = None
            if queued == MANUAL:
                if during_rest:
                    initiative = Initiative()
                    resting = "睡觉" if self._asleep_at(agent.id, woke_at) is not None else "休息"
                    rest_notice = f"我正在{resting}，被{self.config.human.display_name}叫醒了。"
                elif not online and not self._quiet:
                    initiative = await self._initiative(agent.id, woke_at)
                    if initiative.morning is not None:
                        batch = await self._batch(agent, manual=revisit, morning=initiative.morning)
            elif during_rest:
                if queued != SELF:
                    await self._defer(agent.id, queued)
                return

            day = woke_at.date().isoformat()
            trigger = HUMAN if queued == MANUAL else queued
            if queued != MANUAL and not batch.messages:
                if deferred and deferred_key and queued != SELF:
                    await self.store.set_state(deferred_key, "")
                trigger = SELF
            elif trigger == AGENT:
                used = await self.store.agent_turns_on(day)
                cap = self.config.limits.agent_turns_per_day
                if used >= cap:
                    log.info("daily agent turn limit (%d) reached; not waking %s", cap, agent.id)
                    trigger = SELF
                elif await self.round_open():
                    turns_left = cap - used - 1
                else:
                    trigger = SELF
            if trigger == SELF and not await self._can_start_self(agent.id, woke_at, initiative):
                return
            if trigger == HUMAN and deferred == HUMAN:
                await self.store.set_state(ROUND_KEY, "1")
            run_id = await self.store.start_run(
                agent.id, trigger, day, during_rest=rest_notice is not None, initiative=initiative
            )
            if keepalive := self._keepalives.pop(agent.id, None):
                keepalive.cancel()
            if deferred and deferred_key and rest_notice is None:
                await self.store.set_state(deferred_key, "")
            self._active[agent.id] = _ActiveRun(
                quiet=self._quiet,
                woke_at=woke_at,
                initiative=initiative,
                opens_round=trigger == SELF,
                rest_notice=rest_notice,
                new_session=pending.new_session,
                day=day,
            )

        try:
            await self._run(agent, run_id, trigger, batch, turns_left)
        finally:
            if rest_notice is None:
                self._schedule_keepalive(agent)

    async def _initiative(self, agent_id: str, now: datetime) -> Initiative:
        schedule = self._schedules.get(agent_id)
        morning = schedule.morning(now, self._chosen_bedtimes.get(agent_id)) if schedule else None
        if morning and await self.store.get_state(f"morning:{agent_id}") == str(morning.day):
            morning = None
        reminders = await self.store.due_reminders(agent_id, now, morning)
        return Initiative(morning, reminders, drift=await self._drift_due(agent_id, now))

    async def _drift_due(self, agent_id: str, now: datetime) -> bool:
        member = self.config.member(agent_id)
        bounds = member.rhythm.drift_minutes if member else None
        if bounds is None or not self._online(agent_id, now):
            return False
        last = await self.store.last_wake_started(agent_id)
        if last is None:
            return False
        gap = drift_gap_minutes(agent_id, last, bounds)
        return now.astimezone(UTC) - last >= timedelta(minutes=gap)

    async def _can_start_self(self, agent_id: str, now: datetime, plan: Initiative) -> bool:
        limits = self.config.limits
        return bool(
            plan.morning or plan.reminders or plan.drift
        ) and await self.store.self_wake_allowed(
            agent_id,
            now.date().isoformat(),
            limits.self_wakes_per_day,
            None if plan.morning or plan.drift else limits.later_wakes_per_agent_per_day,
        )

    async def _run(
        self,
        agent: MemberConfig,
        run_id: int,
        trigger: str,
        batch: UnreadBatch,
        turns_left: int | None,
    ) -> None:
        run = self._active[agent.id]
        self.hub.set_typing(agent.id, True)
        self.hub.set_activity(agent.id, "thinking")
        counts_as_turn = False
        status = "error"
        error = None
        seen = None
        messages = batch.messages
        timeout = agent.adapter.timeout_seconds if agent.adapter else 300
        try:
            woke_at = run.woke_at
            deadline = asyncio.get_running_loop().time() + timeout
            previous = await self._load_session(agent, run)
            initial_notice = self._record_skim(run, "generate", batch)
            memory = None
            memory_through = None
            session_adapter = isinstance(self.adapters[agent.id], SessionAdapter)
            show_memory = agent.memory is not None and (run.new_session or not session_adapter)
            snapshot = None
            if agent.memory is not None and (show_memory or run.initiative.morning is not None):
                snapshot = await self._memory.wake_snapshot(agent, run.trace)
            if run.new_session and agent.rhythm.session == "idle":
                prompt, memory, run.visible_message_ids = await self._memory.idle_prompt(
                    agent,
                    run.idle_minutes,
                    batch,
                    turns_left,
                    initial_notice,
                    snapshot,
                    status=self.members.status_text(agent.id),
                    self_wake=trigger == SELF,
                    woke_at=woke_at,
                )
                if snapshot is not None:
                    memory_through = batch.through or 0
            else:
                prompt = await self._wake_prompt(
                    agent,
                    run,
                    messages,
                    turns_left,
                    skim_notice=initial_notice,
                    self_wake=trigger == SELF,
                    show_memory=show_memory,
                    snapshot=snapshot,
                )
            schedule = self._schedules.get(agent.id)
            jittered = self._jittered.get(agent.id)
            can_sleep = schedule is not None and schedule.can_sleep(woke_at)
            drowsy = jittered is not None and jittered.drowsy(woke_at)
            if run.rest_notice is not None:
                prompt = f"{run.rest_notice}\n\n{prompt}"
            elif can_sleep or drowsy:
                clock = f"现在 {woke_at:%H:%M}"
                clock += f"，想睡了可以带 {SLEEP_MARKER}。" if can_sleep else "。"
                if drowsy:
                    clock += "有点困了。"
                prompt = f"{clock}\n\n{prompt}"
            threads = snapshot.original.get("threads", "") if snapshot else ""
            if notice := run.initiative.notice(
                woke_at.date(), batch.overnight_count, threads, in_memory=show_memory
            ):
                prompt = f"{notice}\n\n{prompt}"
            final = await self._generate(
                agent,
                run_id,
                run,
                "generate",
                prompt,
                deadline,
                private_memory=memory is not None,
            )
            final = await self._commit_session(agent, run, final, previous, memory_through, memory)
            seen = batch.through
            draft = await self._resolve_look(agent, run_id, final.text, prompt, seen, deadline)
            text = draft
            incoming = (
                await self._unread(agent.id, batch.through or 0)
                if run.rest_notice is None
                else None
            )
            if incoming and incoming.messages and self._asleep_at(agent.id, self._now()) is None:
                run.check_interruption()
                notice = self._record_skim(run, "recheck", incoming)
                reviewed = await self.store.with_reply_previews(incoming.messages)
                run.visible_message_ids.update(message.id for message in reviewed)
                prompt = build_recheck_prompt(self.config, reviewed, draft, skim_notice=notice)
                final = await self._generate(agent, run_id, run, "recheck", prompt, deadline)
                seen = incoming.through
                decision = await self._resolve_look(
                    agent, run_id, final.text, prompt, seen, deadline, prior_draft=draft
                )
                if decision != SEND_MARKER:
                    text = decision
                    messages = incoming.messages

            run.check_interruption()
            with run.trace.step("deliver") as step:
                await self.store.save_run_trace(run_id, run.trace.dump())
                counts_as_turn = await self._respond(agent, run_id, run, messages, text, step)
            status = "ok" if run.last_message else "pass"
        except TimeoutError:
            status, error = "timeout", f"no reply within {timeout}s"
        except asyncio.CancelledError:
            if run.interruption == "stopped":
                status = "stopped"
                if seen is None and run.rest_notice is None:
                    seen = batch.through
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
                seen_through=seen,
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

    @staticmethod
    def _record_skim(run: _ActiveRun, name: str, batch: UnreadBatch) -> str | None:
        if batch.skipped is None:
            return None
        run.trace.skipped[name] = asdict(batch.skipped)
        return batch.skipped.notice()

    async def _load_session(self, agent: MemberConfig, run: _ActiveRun) -> str | None:
        if not isinstance(self.adapters[agent.id], SessionAdapter):
            return None
        stored = await self.store.agent_session(agent.id)
        previous = stored[0] if stored else getattr(agent.adapter, "session_id", None)
        if run.rest_notice is not None:
            run.new_session |= previous is None and agent.rhythm.session != "persistent"
        elif agent.rhythm.session == "daily":
            dated = await self.store.dated_agent_session(agent.id)
            run.new_session |= dated != (previous, run.day)
        elif agent.rhythm.session == "idle":
            assert agent.rhythm.idle_rotate_minutes is not None
            run.bedtime_rotation = (
                await self.store.get_state(f"idle-bedtime-rotate:{agent.id}") is not None
            )
            run.new_session |= run.bedtime_rotation
            last = await self.store.last_successful_wake(
                agent.id, include_keepalive=agent.rhythm.keepalive_minutes is not None
            )
            if last is not None:
                elapsed = (self._now().astimezone(UTC) - last).total_seconds()
                run.idle_minutes = max(0, int(elapsed // 60))
                run.new_session |= elapsed > agent.rhythm.idle_rotate_minutes * 60
            else:
                run.new_session = True
            run.new_session |= previous is None
        if run.initiative.morning is not None and agent.rhythm.session in ("daily", "idle"):
            run.new_session = True
        if not run.new_session:
            if previous is None:
                raise AdapterError("no current session; an initial session ID is required")
            run.session_id = previous
        return previous

    async def _commit_session(
        self,
        agent: MemberConfig,
        run: _ActiveRun,
        final: Final,
        previous: str | None,
        memory_through: int | None,
        memory: MemorySnapshot | None,
    ) -> Final:
        if not isinstance(self.adapters[agent.id], SessionAdapter):
            return final
        session_id = final.session_id if run.new_session else run.session_id
        if not session_id or (run.new_session and session_id == previous):
            raise AdapterError("adapter did not return a new session ID")
        run.check_interruption()
        if memory is not None:
            assert agent.memory and run.day
            parts = _split_memory_reply(final.text)
            if parts is None:
                raise MemoryError_("expected a leading JSON memory object")
            notes, draft = parts
            if not draft.strip():
                raise MemoryError_("expected a memory update followed by a chat reply")
            try:
                with run.trace.step("memory"):
                    await memory.publish(agent.memory, date.fromisoformat(run.day), notes)
            except (MemoryError_, OSError) as exc:
                log.warning(
                    "memory update for %s rejected: %s", agent.id, run.trace.error_text(str(exc))
                )
                memory_through = None
            final = replace(final, text=draft.strip())
        await self.store.set_agent_session(
            agent.id,
            session_id,
            fallback=previous,
            day=run.day if agent.rhythm.session == "daily" and run.rest_notice is None else None,
            memory_through=memory_through,
            clear_bedtime_rotation=run.bedtime_rotation,
        )
        run.session_id = session_id
        return final

    async def _resolve_look(
        self,
        agent: MemberConfig,
        run_id: int,
        text: str,
        context: str,
        through: int | None,
        deadline: float,
        *,
        prior_draft: str | None = None,
    ) -> str:
        run = self._active[agent.id]
        clean, target = parse_look(text)
        if target is None or run.trace.look is not None:
            return clean
        run.trace.look = {"message_id": target, "found": False}
        history = await self.store.messages_around(target, through or 0)
        run.trace.look["found"] = bool(history)
        run.visible_message_ids.update(message.id for message in history)
        history = await self.store.with_reply_previews(history)
        keep_prior = prior_draft is not None and clean in ("", SEND_MARKER)
        draft = prior_draft if keep_prior else clean
        assert draft is not None
        prompt = build_look_prompt(self.config, target, history, draft)
        if not isinstance(self.adapters[agent.id], SessionAdapter):
            prompt = f"{context}\n\n{prompt}"
        final = await self._generate(agent, run_id, run, "look", prompt, deadline)
        revised, _ = parse_look(final.text)
        if revised == SEND_MARKER:
            return SEND_MARKER if keep_prior else draft
        return revised

    async def _respond(
        self,
        agent: MemberConfig,
        run_id: int,
        run: _ActiveRun,
        messages: list[Message],
        text: str,
        step: TraceStep,
    ) -> bool:
        text, reminders = parse_later(
            text, self._now(), has_schedule=agent.schedule.online is not None
        )
        text, status = parse_status(text)
        text, reactions = parse_reactions(text)
        text, reply_to = parse_reply_target(text)
        if reply_to not in run.visible_message_ids:
            reply_to = None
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
        await self.store.add_reminders(agent.id, reminders)
        if status is not None:
            await self.members.set_status(agent, status)
        if SLEEP_MARKER in text:
            await self._choose_bedtime(agent, run, step)
        if bubbles:
            await self._post_bubbles(agent.id, run_id, run, bubbles, ended, step, reply_to=reply_to)
        return bool(bubbles) or (not reactions and status is None)

    async def _choose_bedtime(self, agent: MemberConfig, run: _ActiveRun, step: TraceStep) -> None:
        agent_id = agent.id
        async with self._schedule_lock:
            run.check_interruption()
            now = self._now()
            schedule = self._schedules.get(agent_id)
            if (
                run.rest_notice is None
                and schedule
                and schedule.can_sleep(now)
                and self._asleep_at(agent_id, now) is None
            ):
                stamp = now.isoformat()
                await self.store.set_state(f"asleep:{agent_id}", stamp)
                self._chosen_bedtimes[agent_id] = now
                step.event({"type": "sleep", "asleep_at": stamp})
                self._queue_bedtime(agent, now)
                self._publish_schedule(self._now())
            else:
                step.event({"type": "sleep", "asleep_at": None})

    async def _post_bubbles(
        self,
        agent_id: str,
        run_id: int,
        run: _ActiveRun,
        bubbles: list[str],
        ended: bool,
        step: TraceStep,
        *,
        reply_to: int | None,
    ) -> None:
        mentions: set[str] = set()
        reply_meta = (
            {"run_id": run_id, "thought_ms": run.trace.thought_ms}
            if self.config.run_log.message_thoughts
            else {}
        )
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
                reply_to=reply_to if index == 0 else None,
                meta={**reply_meta, "end": True} if last and ended else reply_meta,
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
        *,
        private_memory: bool = False,
    ) -> Final:
        if name in ("generate", "recheck"):
            typing = self.hub.typing()
            for member in self.config.members:
                if member.kind == "human" and member.id in typing:
                    prompt += f"\n\n{member.display_name}正在输入"
        self.hub.set_activity(agent.id, "thinking")
        with run.trace.step(name, prompt) as step:
            await self.store.save_run_trace(run_id, run.trace.dump())
            run.check_interruption()
            try:
                final = await run.wait_for(
                    self._stream(
                        agent.id, run, prompt, deadline, step, private_memory=private_memory
                    )
                )
                if final.cost_is_cumulative:
                    step.cumulative_cost_usd = final.cost_usd
                else:
                    step.data["cost_usd"] = final.cost_usd
                return final
            finally:
                if (total := step.cumulative_cost_usd) is not None:
                    step.data["reported_total_cost_usd"] = total
                    session_id = step.session_id or run.session_id
                    if session_id is not None:
                        step.data["cost_usd"] = await self.store.claude_cost_delta(
                            session_id, total
                        )
                if (cost := step.data["cost_usd"]) is not None:
                    run.cost_usd = round((run.cost_usd or 0) + cost, 6)

    async def _stream(
        self,
        agent_id: str,
        run: _ActiveRun,
        prompt: str,
        deadline: float,
        step: TraceStep,
        *,
        private_memory: bool,
    ) -> Final:
        final = None
        markers = MarkerFilter()
        started = False
        memory_prefix = "" if private_memory else None
        adapter = self.adapters[agent_id]
        events = (
            adapter.run_session(prompt, run.session_id)
            if isinstance(adapter, SessionAdapter)
            else adapter.run(prompt)
        )
        async with asyncio.timeout_at(deadline):
            async for event in events:
                if isinstance(event, Delta):
                    text = event.text
                    if memory_prefix is not None:
                        memory_prefix += text
                        if "}" not in text or (parts := _split_memory_reply(memory_prefix)) is None:
                            continue
                        _, text = parts
                        memory_prefix = None
                    if not started and markers.feed(text).strip():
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

    async def _wake_prompt(
        self,
        agent: MemberConfig,
        run: _ActiveRun,
        messages: list[Message],
        turns_left: int | None,
        *,
        skim_notice: str | None,
        self_wake: bool,
        show_memory: bool,
        snapshot: MemorySnapshot | None,
    ) -> str:
        first = None
        session_adapter = isinstance(self.adapters[agent.id], SessionAdapter)
        continuing = (
            agent.rhythm.session in ("daily", "idle") and session_adapter and not run.new_session
        )
        if show_memory:
            assert run.day is not None
            first, yesterday = await self._memory.daily_context(
                date.fromisoformat(run.day), snapshot
            )
            recap_ids = {message.id for message in yesterday}
            run.visible_message_ids.update(recap_ids)
            messages = [message for message in messages if message.id not in recap_ids]
        run.visible_message_ids.update(message.id for message in messages)
        messages = await self.store.with_reply_previews(messages)
        persona = None
        if not continuing and first is None and agent.persona_file is not None:
            try:
                with run.trace.step("persona_read"):
                    persona = await asyncio.to_thread(read_persona_file, agent)
            except (MemoryError_, OSError) as exc:
                log.warning(
                    "persona read for %s failed: %s", agent.id, run.trace.error_text(str(exc))
                )
        return build_prompt(
            self.config,
            agent,
            messages,
            persona,
            turns_left,
            skim_notice=skim_notice,
            continuing=continuing,
            first_context=first,
            status=self.members.status_text(agent.id),
            self_wake=self_wake,
            woke_at=run.woke_at,
        )
