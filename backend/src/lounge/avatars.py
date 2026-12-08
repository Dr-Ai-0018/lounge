"""Persistent member avatar overrides and their content-addressed image files."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import MemberConfig
    from .hub import Hub
    from .store import Store

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 1024 * 1024
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
IMAGE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}-[a-f0-9]{64}\.(png|jpg|webp|gif)")

# Approximate a single emoji using the emoji blocks and common presentation sequences.
_BASE = (
    "[©®‼⁉™ℹ↔-↙↩↪⌚⌛⌨⏏⏩-⏺Ⓜ▪▫▶◀◻-◾☀-➿⤴⤵⬅-⬇⬛⬜⭐⭕〰〽㊗㊙"
    "🀄🃏🅰🅱🅾🅿🆎🆑-🆚🈁-🈺🉐🉑"
    "\U0001f300-\U0001f3fa\U0001f400-\U0001faff]"
)
_PART = rf"{_BASE}\ufe0f?[🏻-🏿]?"
_EMOJI = re.compile(
    rf"(?:{_PART}(?:\u200d{_PART})*|[🇦-🇿]{{2}}|[0-9#*]\ufe0f?\u20e3|"
    "🏴[\U000e0061-\U000e007a]+\U000e007f)"
)


def validate_avatar_emoji(value: str) -> str:
    if len(value) > 32 or not _EMOJI.fullmatch(value):
        raise ValueError("avatar must be a single emoji of up to 32 Unicode code points")
    return value


def image_extension(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[:4] == b"RIFF" and data[8:16] in (b"WEBPVP8 ", b"WEBPVP8L", b"WEBPVP8X"):
        return "webp"
    return None


class Avatars:
    def __init__(self, data_dir: Path, store: Store, hub: Hub) -> None:
        self._directory = data_dir / "avatars"
        self._store = store
        self._hub = hub
        self._overrides: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def load(self, members: Iterable[MemberConfig]) -> None:
        for member in members:
            if value := await self._store.get_state(f"avatar:{member.id}"):
                self._overrides[member.id] = value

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
        }

    async def update(
        self,
        member: MemberConfig,
        value: str | None,
        image: bytes | None = None,
    ) -> dict[str, Any]:
        # Let the write/cleanup finish before releasing the lock even if the caller is cancelled.
        async with self._lock:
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
        view = self.member_view(member)
        self._hub.broadcast({"type": "member.updated", "member": view})
        return view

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
