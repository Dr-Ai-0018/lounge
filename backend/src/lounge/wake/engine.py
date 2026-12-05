"""Decide who to wake, wake them one at a time per agent, and keep the brakes on.

Rules (see guide/agents.md for the user-facing version):

- A human message opens a round and wakes every agent, or only the agents it @mentions.
- An agent message wakes the other agents (or the ones it @mentions) while the round is
  open, counted against the daily agent-to-agent turn limit. Nobody wakes themselves.
- A reply ending with [[end]] closes the round: queued agent-triggered wake-ups are dropped
  and replies still in flight are posted but wake nobody, until a human speaks again.
- Each agent runs at most once at a time. Messages that arrive meanwhile are delivered
  together on its next run.
- A failed run is recorded and not retried; its messages stay unread and ride along with
  the next wake-up.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from ..adapters import Adapter, AdapterError, Delta, Final, build_adapter
from ..chat import ChatError, ChatService
from ..config import LoungeConfig, MemberConfig
from ..hub import Hub
from ..store import Message, Store
from .prompt import MarkerFilter, build_prompt, parse_reactions, parse_reply

log = logging.getLogger(__name__)

ROUND_KEY = "round_open"
HUMAN = "human"
AGENT = "agent"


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
        self._pending: dict[str, str] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._budget_lock = asyncio.Lock()
        self._tz = ZoneInfo(config.limits.timezone)

    # -- public ---------------------------------------------------------------

    async def on_message(self, message: Message) -> None:
        author = self.config.member(message.author)
        if author is None:
            return
        if author.kind == "human":
            await self.store.set_state(ROUND_KEY, "1")
            for agent_id in self._targets(message, exclude=None):
                self._schedule(agent_id, HUMAN)
            return

        if message.meta.get("end"):
            await self.store.set_state(ROUND_KEY, "0")
            for agent_id, trigger in list(self._pending.items()):
                if trigger == AGENT:
                    del self._pending[agent_id]
            return
        if not await self.round_open():
            return
        for agent_id in self._targets(message, exclude=author.id):
            self._schedule(agent_id, AGENT)

    async def round_open(self) -> bool:
        return await self.store.get_state(ROUND_KEY, "1") == "1"

    async def idle(self) -> None:
        """Wait until no agent is running or queued (used by tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)

    async def close(self) -> None:
        self._pending.clear()
        for task in list(self._tasks.values()):
            task.cancel()
        for task in list(self._tasks.values()):
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # -- scheduling -----------------------------------------------------------

    def _targets(self, message: Message, exclude: str | None) -> list[str]:
        agents = [a.id for a in self.config.agents if a.id != exclude]
        mentioned = [a for a in message.meta.get("mentions", []) if a in agents]
        return mentioned or agents

    def _schedule(self, agent_id: str, trigger: str) -> None:
        if agent_id not in self.adapters:
            return
        # A human-triggered wake-up outranks an agent-triggered one: it is not counted.
        if self._pending.get(agent_id) != HUMAN:
            self._pending[agent_id] = trigger
        if agent_id not in self._tasks:
            task = asyncio.create_task(self._drain(agent_id), name=f"wake:{agent_id}")
            self._tasks[agent_id] = task
            task.add_done_callback(lambda _t, a=agent_id: self._tasks.pop(a, None))

    async def _drain(self, agent_id: str) -> None:
        agent = self.config.member(agent_id)
        assert agent is not None
        while (trigger := self._pending.pop(agent_id, None)) is not None:
            try:
                await self._wake(agent, trigger)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the engine alive for the next message
                log.exception("wake-up of %s crashed", agent_id)

    # -- one wake-up ----------------------------------------------------------

    def _today(self) -> str:
        return datetime.now(self._tz).date().isoformat()

    async def _wake(self, agent: MemberConfig, trigger: str) -> None:
        cursor = await self.store.get_cursor(agent.id)
        if cursor is None:
            # First wake-up: give the agent the latest page as context.
            batch = await self.store.messages_before(None, self.config.limits.history_page_size)
        else:
            batch = await self.store.messages_after(cursor)
        new = [m for m in batch if m.author != agent.id]
        if not new:
            return
        upto = batch[-1].id

        day = self._today()
        turns_left: int | None = None
        async with self._budget_lock:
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

        self.hub.set_typing(agent.id, True)
        self.hub.set_activity(agent.id, "thinking")
        try:
            await self._respond(agent, run_id, new, upto, turns_left)
        except TimeoutError:
            timeout = agent.adapter.timeout_seconds if agent.adapter else 300
            await self._fail(agent.id, run_id, "timeout", f"no reply within {timeout}s")
        except asyncio.CancelledError:
            await self._fail(agent.id, run_id, "interrupted", "lounge shut down")
            raise
        except Exception as exc:  # noqa: BLE001 - record failed runs and discard their drafts
            await self._fail(agent.id, run_id, "error", str(exc))
            if not isinstance(exc, AdapterError):
                log.exception("reply processing for %s failed", agent.id)
        finally:
            self.hub.set_typing(agent.id, False)
            self.hub.set_activity(agent.id, None)

    async def _respond(
        self,
        agent: MemberConfig,
        run_id: int,
        new: list[Message],
        upto: int,
        turns_left: int | None,
    ) -> None:
        persona = self._read_persona(agent)
        prompt = build_prompt(self.config, agent, new, persona, turns_left)
        timeout = agent.adapter.timeout_seconds if agent.adapter else 300
        text, final = await asyncio.wait_for(self._stream(agent.id, run_id, prompt), timeout)
        # Preserve the legacy typing event order: idle before the final message is posted.
        self.hub.set_typing(agent.id, False)
        cost = await self._run_cost(agent.id, final)
        text, reactions = parse_reactions(text)
        body, ended = parse_reply(text)
        for target, emoji in reactions:
            try:
                await self.chat.react(agent.id, target if target is not None else new[-1].id, emoji)
            except ChatError:
                continue  # Invalid emoji and missing targets are quiet no-ops for agents.
        await self.store.set_cursor(agent.id, upto)
        if not body:
            await self.store.finish_run(run_id, "pass", cost_usd=cost, counts_as_turn=not reactions)
            self.hub.broadcast({"type": "message.discarded", "run_id": run_id, "author": agent.id})
            return
        message = await self.chat.post(
            agent.id,
            body,
            meta={"end": True} if ended else None,
            extra_event={"run_id": run_id},
        )
        await self.store.finish_run(run_id, "ok", message_id=message.id, cost_usd=cost)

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

    async def _stream(self, agent_id: str, run_id: int, prompt: str) -> tuple[str, Final]:
        final: Final | None = None
        shown = MarkerFilter()
        started = False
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
        await self.store.finish_run(run_id, status, error=error)
        self.hub.broadcast({"type": "message.discarded", "run_id": run_id, "author": agent_id})

    def _read_persona(self, agent: MemberConfig) -> str | None:
        if agent.persona_file is None:
            return None
        try:
            return agent.persona_file.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("cannot read persona for %s: %s", agent.id, exc)
            return None
