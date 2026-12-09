"""Persistent member status and avatar overrides."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, TypedDict

from .avatars import IMAGE_NAME, IMAGE_TYPES
from .store import utcnow

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import MemberConfig
    from .hub import Hub
    from .store import Store

log = logging.getLogger(__name__)


class MemberStatus(TypedDict):
    text: str
    set_at: str


class Members:
    def __init__(self, data_dir: Path, store: Store, hub: Hub) -> None:
        self._directory = data_dir / "avatars"
        self._store = store
        self._hub = hub
        self._overrides: dict[str, str] = {}
        self._statuses: dict[str, MemberStatus] = {}
        self._avatar_lock = asyncio.Lock()

    async def load(self, members: Iterable[MemberConfig]) -> None:
        for member in members:
            if value := await self._store.get_state(f"avatar:{member.id}"):
                self._overrides[member.id] = value
            if value := await self._store.get_state(f"status:{member.id}"):
                self._statuses[member.id] = json.loads(value)

    def status_text(self, member_id: str) -> str | None:
        status = self._statuses.get(member_id)
        return status["text"] if status else None

    async def set_status(self, member: MemberConfig, text: str) -> None:
        # Each member's status writes are serialized by the wake engine.
        if self.status_text(member.id) == (text or None):
            return
        key = f"status:{member.id}"
        if text:
            status: MemberStatus = {"text": text, "set_at": utcnow()}
            await self._store.set_state(key, json.dumps(status, ensure_ascii=False))
            self._statuses[member.id] = status
        else:
            await self._store.delete_state(key)
            del self._statuses[member.id]
        self._publish(member)

    def member_view(self, member: MemberConfig) -> dict[str, Any]:
        value = self._overrides.get(member.id)
        if value and IMAGE_NAME.fullmatch(value):
            avatar = {"type": "image", "url": f"/avatars/{value}"}
        elif emoji := value or member.avatar_emoji:
            avatar = {"type": "emoji", "emoji": emoji}
        else:
            avatar = None
        return {
            "id": member.id,
            "display_name": member.display_name,
            "kind": member.kind,
            "color": member.color,
            "avatar": avatar,
            "status": self._statuses.get(member.id),
        }

    def _publish(self, member: MemberConfig) -> dict[str, Any]:
        view = self.member_view(member)
        self._hub.broadcast({"type": "member.updated", "member": view})
        return view

    async def update(
        self,
        member: MemberConfig,
        value: str | None,
        image: bytes | None = None,
    ) -> dict[str, Any]:
        # Let the write/cleanup finish before releasing the lock even if the caller is cancelled.
        async with self._avatar_lock:
            task = asyncio.create_task(self._update(member, value, image))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def _update(
        self, member: MemberConfig, value: str | None, image: bytes | None
    ) -> dict[str, Any]:
        previous = self._overrides.get(member.id)
        if image is not None:
            assert value is not None
            await asyncio.to_thread(self._write_image, value, image)
        try:
            key = f"avatar:{member.id}"
            if value is None:
                await self._store.delete_state(key)
            else:
                await self._store.set_state(key, value)
        except Exception:
            if image is not None and value != previous:
                await asyncio.to_thread(self._remove_image, value)
            raise

        if value is None:
            self._overrides.pop(member.id, None)
        else:
            self._overrides[member.id] = value
        if previous and previous != value:
            await asyncio.to_thread(self._remove_image, previous)
        return self._publish(member)

    async def update_image(
        self, member: MemberConfig, data: bytes, extension: str
    ) -> dict[str, Any]:
        name = f"{member.id}-{hashlib.sha256(data).hexdigest()}.{extension}"
        return await self.update(member, name, data)

    async def read_image(self, name: str) -> tuple[bytes, str] | None:
        match = IMAGE_NAME.fullmatch(name)
        if match is None or name not in self._overrides.values():
            return None
        try:
            data = await asyncio.to_thread((self._directory / name).read_bytes)
        except FileNotFoundError:
            return None
        return data, IMAGE_TYPES[match[1]]

    def _write_image(self, name: str, data: bytes) -> None:
        self._directory.mkdir(mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=self._directory, delete_on_close=False) as file:
            file.write(data)
            file.close()
            Path(file.name).replace(self._directory / name)

    def _remove_image(self, name: str | None) -> None:
        if name is None or not IMAGE_NAME.fullmatch(name):
            return
        try:
            (self._directory / name).unlink(missing_ok=True)
        except OSError:
            log.warning("could not remove superseded avatar %s", name, exc_info=True)
