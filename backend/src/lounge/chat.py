"""Posting messages: validation, mention parsing, persistence, broadcast, listener fan-out.

Both the WebSocket handler (humans) and the wake engine (agents) post through here, so every
message follows the same path regardless of who wrote it.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Protocol

from .config import LoungeConfig
from .hub import Hub
from .store import Message, Store

log = logging.getLogger(__name__)


class MessageListener(Protocol):
    async def on_message(self, message: Message) -> None: ...


class ChatError(ValueError):
    """A message was rejected; the text is safe to show the sender."""


def find_mentions(config: LoungeConfig, body: str, author: str) -> list[str]:
    """Member ids mentioned as `@id` or `@display name`, excluding the author."""
    lowered = body.casefold()
    found = []
    for m in config.members:
        if m.id == author:
            continue
        by_id = re.search(rf"@{re.escape(m.id)}(?![\w-])", lowered)
        if by_id or f"@{m.display_name.casefold()}" in lowered:
            found.append(m.id)
    return found


class ChatService:
    def __init__(self, config: LoungeConfig, store: Store, hub: Hub) -> None:
        self.config = config
        self.store = store
        self.hub = hub
        self.listeners: list[MessageListener] = []

    async def post(
        self,
        author: str,
        body: str,
        reply_to: int | None = None,
        meta: dict[str, Any] | None = None,
        extra_event: dict[str, Any] | None = None,
    ) -> Message:
        if self.config.member(author) is None:
            raise ChatError(f"unknown author {author!r}")
        body = body.strip()
        if not body:
            raise ChatError("message is empty")
        limit = self.config.limits.max_message_chars
        if len(body) > limit:
            raise ChatError(f"message is longer than {limit} characters")
        meta = dict(meta or {})
        mentions = find_mentions(self.config, body, author)
        if mentions:
            meta["mentions"] = mentions
        try:
            message = await self.store.add_message(author, body, reply_to, meta)
        except ValueError as exc:
            raise ChatError(str(exc)) from exc
        event = {"type": "message.created", "message": message.to_dict(), **(extra_event or {})}
        self.hub.broadcast(event)
        for listener in self.listeners:
            try:
                await listener.on_message(message)
            except Exception:  # noqa: BLE001 - a listener bug must not lose the message
                log.exception("message listener failed for message %s", message.id)
        return message
