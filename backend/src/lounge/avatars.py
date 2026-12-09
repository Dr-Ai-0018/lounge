"""Validate member avatar uploads and identify content-addressed files."""

import re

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
