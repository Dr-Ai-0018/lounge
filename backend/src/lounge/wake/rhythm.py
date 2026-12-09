"""Assemble bounded session context and consolidate memory under the caller's session lock."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ..adapters import AdapterError, Final, SessionAdapter
from ..config import SKIM_RECENT_MESSAGES, LoungeConfig, MemberConfig, MemoryConfig
from ..store import Message, Store, UnreadBatch
from .initiative import parse_later
from .memory import (
    MemoryError_,
    memory_packet,
    parse_update,
    publish_memory,
    read_memory,
    read_persona_file,
)
from .prompt import (
    build_bedtime_prompt,
    build_day_context,
    build_idle_consolidation,
    build_idle_context,
    build_prompt,
)
from .trace import RunTrace

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MemorySnapshot:
    original: dict[str, str]
    persona: str

    def packet(self) -> str:
        return memory_packet({"persona": self.persona} | self.original)

    async def publish(self, config: MemoryConfig, day: date, text: str) -> None:
        await asyncio.to_thread(
            publish_memory,
            config,
            day,
            self.original,
            parse_update(text),
        )


class SessionMemory:
    def __init__(self, config: LoungeConfig, store: Store, now: Callable[[], datetime]) -> None:
        self.config = config
        self.store = store
        self._now = now
        self._tz = ZoneInfo(config.limits.timezone)

    def _midnight(self, day: date) -> str:
        return datetime.combine(day, time.min, self._tz).isoformat()

    async def daily_context(
        self, today: date, snapshot: MemorySnapshot | None
    ) -> tuple[str, list[Message]]:
        yesterday = await self.store.messages_in_day(
            self._midnight(today - timedelta(days=1)), self._midnight(today), 20
        )
        yesterday = await self.store.with_reply_previews(yesterday)
        packet = snapshot.packet() if snapshot else ""
        return build_day_context(self.config, packet, yesterday), yesterday

    async def consolidate(self, agent: MemberConfig, day: date, adapter: SessionAdapter) -> str:
        if agent.rhythm.session == "idle":
            return await self._consolidate_idle_manually(agent, day, adapter)
        day_str = day.isoformat()
        feedback = await self.store.social_feedback(
            agent.id, self._midnight(day), self._midnight(day + timedelta(days=1))
        )
        if not feedback.sent:
            return "no_chat"
        state_key = f"consolidated:{agent.id}:{day_str}"
        if await self.store.get_state(state_key) is not None:
            return "already_done"
        session = await self.store.dated_agent_session(agent.id)
        if session is None or session[1] != day_str:
            raise MemoryError_("the requested day's session is no longer current")
        assert agent.memory
        snapshot = await self._memory_snapshot(agent)
        editable_packet = memory_packet(
            {name: value for name, value in snapshot.original.items() if name != "persona"}
        )
        prompt = build_bedtime_prompt(
            day_str, feedback, editable_packet, agent.memory.budget_tokens
        )
        await self._run_consolidation(agent, day, adapter, session[0], snapshot, prompt)
        await self.store.set_state(state_key, "1")
        return "ok"

    async def _consolidate_idle_manually(
        self, agent: MemberConfig, day: date, adapter: SessionAdapter
    ) -> str:
        assert agent.memory
        through = await self.store.latest_message_id()
        excerpt, own = await self._idle_excerpt(agent.id, through)
        if not own:
            return "no_chat"
        session = await self.store.agent_session(agent.id)
        session_id = session[0] if session else getattr(agent.adapter, "session_id", None)
        if session_id is None:
            raise MemoryError_("there is no current session to consolidate")
        snapshot = await self._memory_snapshot(agent)
        prompt = f"我现在记着这些：\n{snapshot.packet()}\n\n" + build_idle_consolidation(
            self.config, excerpt, own, agent.memory.budget_tokens, with_reply=False
        )
        await self._run_consolidation(agent, day, adapter, session_id, snapshot, prompt)
        await self.store.set_state(f"idle-memory-through:{agent.id}", str(through))
        return "ok"

    async def _run_consolidation(
        self,
        agent: MemberConfig,
        day: date,
        adapter: SessionAdapter,
        session_id: str,
        snapshot: MemorySnapshot,
        prompt: str,
    ) -> None:
        assert agent.adapter and agent.memory
        final = None
        async with asyncio.timeout(agent.adapter.timeout_seconds):
            async for event in adapter.run_session(prompt, session_id):
                if isinstance(event, Final):
                    final = event
        if final is None or (final.session_id and final.session_id != session_id):
            raise AdapterError("adapter did not finish in the selected session")
        if final.cost_is_cumulative and final.cost_usd is not None:
            await self.store.claude_cost_delta(session_id, final.cost_usd)
        notes, reminders = parse_later(
            final.text, self._now(), has_schedule=agent.schedule.online is not None
        )
        await snapshot.publish(agent.memory, day, notes)
        await self.store.add_reminders(agent.id, reminders)

    @staticmethod
    def _read_snapshot(agent: MemberConfig) -> MemorySnapshot:
        assert agent.memory
        original = read_memory(agent.memory)
        persona = original.get("persona")
        if persona is None:
            persona = read_persona_file(agent) or f"我是{agent.display_name}。"
        return MemorySnapshot(original, persona)

    async def _memory_snapshot(self, agent: MemberConfig) -> MemorySnapshot:
        return await asyncio.to_thread(self._read_snapshot, agent)

    async def wake_snapshot(self, agent: MemberConfig, trace: RunTrace) -> MemorySnapshot | None:
        try:
            with trace.step("memory_read"):
                return await self._memory_snapshot(agent)
        except (MemoryError_, OSError) as exc:
            log.warning("memory read for %s failed: %s", agent.id, trace.error_text(str(exc)))
            return None

    async def _idle_excerpt(
        self, agent_id: str, through: int
    ) -> tuple[list[Message], list[Message]]:
        checkpoint = await self.store.get_state(f"idle-memory-through:{agent_id}", "0")
        after = int(checkpoint or "0")
        own = await self.store.recent_own_messages(agent_id, after, through, 8)
        if not own:
            return [], []
        seen = min(await self.store.get_cursor(agent_id) or 0, through)
        excerpt = {
            message.id: message
            for message in await self.store.messages_before(seen + 1, 12)
            if message.id > after
        }
        excerpt.update((message.id, message) for message in own)
        return sorted(excerpt.values(), key=lambda message: message.id), own

    async def idle_prompt(
        self,
        agent: MemberConfig,
        idle_minutes: int | None,
        batch: UnreadBatch,
        turns_left: int | None,
        skim_notice: str | None,
        snapshot: MemorySnapshot | None,
        *,
        status: str | None,
        self_wake: bool,
        woke_at: datetime,
    ) -> tuple[str, MemorySnapshot | None, set[int]]:
        assert agent.memory
        through = batch.through or 0
        cursor = await self.store.get_cursor(agent.id) or 0
        shown = {message.id for message in batch.messages}
        old, own = (
            await self._idle_excerpt(agent.id, through)
            if snapshot is not None and agent.rhythm.consolidate
            else ([], [])
        )
        old_ids = {message.id for message in old}
        recent = [
            message
            for message in await self.store.messages_before(through + 1, SKIM_RECENT_MESSAGES)
            if message.id not in shown
            and message.id not in old_ids
            and (message.id <= cursor or message.author == agent.id)
        ]
        old = [message for message in old if message.id not in shown]
        recent = await self.store.with_reply_previews(recent)
        messages = await self.store.with_reply_previews(batch.messages)
        packet = snapshot.packet() if snapshot else ""
        first = build_idle_context(self.config, packet, recent, idle_minutes)
        prompt = build_prompt(
            self.config,
            agent,
            messages,
            None,
            turns_left,
            skim_notice=skim_notice,
            first_context=first,
            status=status,
            self_wake=self_wake,
            woke_at=woke_at,
        )
        if own:
            old = await self.store.with_reply_previews(old)
            prompt += (
                "\n"
                + build_idle_consolidation(
                    self.config,
                    old,
                    own,
                    agent.memory.budget_tokens,
                    with_reply=True,
                )
                + "\n"
            )
        shown.update(message.id for message in recent + old)
        return prompt, snapshot if own else None, shown
