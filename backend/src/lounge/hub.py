"""In-memory room state: live connections, presence and who is typing.

Nothing here is persisted. Every connection gets its own outbound queue and writer task, so
a slow client never stalls the room, and events that happen while a client is still being
sent its snapshot are held back until the snapshot is out.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol

from .auth import SESSION_CLOSE_CODE

log = logging.getLogger(__name__)

# A human who stops sending typing pings is considered idle after this many seconds.
HUMAN_TYPING_TTL = 6.0
# A client this far behind is dropped rather than buffered forever.
MAX_QUEUED_EVENTS = 1000


class Socket(Protocol):
    async def send_json(self, data: Any) -> None: ...

    async def close(self, code: int = 1000) -> None: ...


class Client:
    def __init__(self, socket: Socket, member_id: str) -> None:
        self.socket = socket
        self.member_id = member_id
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(MAX_QUEUED_EVENTS)
        self.dead = False

    def push(self, event: dict[str, Any]) -> None:
        if self.dead:
            return
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            log.warning("client of %s fell too far behind; dropping it", self.member_id)
            self.dead = True

    async def pump(
        self,
        first: dict[str, Any],
        skip_created_upto: int = 0,
        *,
        can_send: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        """Send `first`, then drain the queue forever. Queued `message.created` events for
        messages already included in `first` (id <= skip_created_upto) are dropped."""

        async def deliver(event: dict[str, Any]) -> bool:
            if can_send is not None:
                if not await can_send():
                    if not self.dead:
                        self.dead = True
                        await self.socket.close(code=SESSION_CLOSE_CODE)
                    return False
                if self.dead:
                    return False
            await self.socket.send_json(event)
            return True

        try:
            if not await deliver(first):
                return
            while not self.dead:
                event = await self._queue.get()
                if (
                    event.get("type") == "message.created"
                    and event["message"]["id"] <= skip_created_upto
                ):
                    continue
                if not await deliver(event):
                    return
        except Exception:  # noqa: BLE001 - a dead socket must not break the room
            log.debug("client writer for %s stopped", self.member_id, exc_info=True)
            self.dead = True
        if self.dead:
            with contextlib.suppress(Exception):
                await self.socket.close(code=1011)


class Hub:
    def __init__(self) -> None:
        self._clients: set[Client] = set()
        self._typing: dict[str, asyncio.TimerHandle | None] = {}
        self._activity: dict[str, Literal["thinking", "typing"]] = {}

    # -- connections & presence -------------------------------------------------

    def online(self) -> list[str]:
        return sorted({c.member_id for c in self._clients if not c.dead})

    def join(self, socket: Socket, member_id: str) -> Client:
        """Register a connection. Its queue holds events until `Client.pump` starts."""
        was_online = member_id in self.online()
        client = Client(socket, member_id)
        self._clients.add(client)
        if not was_online:
            self.broadcast({"type": "presence", "online": self.online()})
        return client

    def leave(self, client: Client) -> None:
        self._clients.discard(client)
        member_id = client.member_id
        if member_id in self.online():
            return
        self._clear_typing(member_id)
        self.broadcast({"type": "presence", "online": self.online()})

    def broadcast(self, event: dict[str, Any]) -> None:
        for client in list(self._clients):
            client.push(event)

    # -- typing -----------------------------------------------------------------

    def typing(self) -> list[str]:
        return sorted(self._typing)

    def set_typing(self, member_id: str, on: bool, ttl: float | None = None) -> None:
        """Mark a member as typing (optionally auto-expiring) or idle; broadcast on change."""
        was_typing = member_id in self._typing
        old = self._typing.pop(member_id, None)
        if old is not None:
            old.cancel()
        if on:
            handle = None
            if ttl is not None:
                handle = asyncio.get_running_loop().call_later(
                    ttl, self.set_typing, member_id, False
                )
            self._typing[member_id] = handle
        if on != was_typing:
            self.broadcast({"type": "typing", "members": self.typing()})

    def _clear_typing(self, member_id: str) -> None:
        if member_id in self._typing:
            self.set_typing(member_id, False)

    def activity(self) -> dict[str, Literal["thinking", "typing"]]:
        return dict(self._activity)

    def set_activity(self, agent_id: str, state: Literal["thinking", "typing"] | None) -> None:
        if self._activity.get(agent_id) == state:
            return
        if state is None:
            self._activity.pop(agent_id, None)
        else:
            self._activity[agent_id] = state
        self.broadcast({"type": "activity", "members": self.activity()})

    def close(self) -> None:
        for handle in self._typing.values():
            if handle is not None:
                handle.cancel()
        self._typing.clear()
        self._activity.clear()
        self._clients.clear()
