"""Upload member avatars and serve their immutable image URLs."""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response

from .auth_http import require_room_origin
from .avatars import MAX_IMAGE_BYTES, image_extension, validate_avatar_emoji
from .config import LoungeConfig, MemberConfig
from .members import Members

MAX_EMOJI_BODY_BYTES = 1024


async def _read_upload(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_IMAGE_BYTES:
            raise HTTPException(413, "avatar upload exceeds 1 MiB")
        body.extend(chunk)
    return bytes(body)


def _read_emoji(body: bytes) -> str:
    if len(body) > MAX_EMOJI_BODY_BYTES:
        raise HTTPException(413, "emoji request exceeds 1 KiB")
    try:
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("emoji"), str):
            raise ValueError("expected an emoji string")
        return validate_avatar_emoji(payload["emoji"])
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "expected a JSON object with a single emoji") from exc


def mount_avatars(app: FastAPI, config: LoungeConfig) -> None:
    def writable_member(request: Request, member_id: str) -> MemberConfig:
        require_room_origin(request, config)
        member = config.member(member_id)
        if member is None:
            raise HTTPException(404, "unknown member")
        return member

    @app.put("/api/members/{member_id}/avatar")
    async def put_avatar(member_id: str, request: Request) -> dict[str, Any]:
        member = writable_member(request, member_id)
        members: Members = app.state.engine.members
        body = await _read_upload(request)
        if extension := image_extension(body):
            return await members.update_image(member, body, extension)
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type == "application/json":
            return await members.update(member, _read_emoji(body))
        raise HTTPException(415, "avatar image must be PNG, JPEG, WebP or GIF")

    @app.delete("/api/members/{member_id}/avatar")
    async def delete_avatar(member_id: str, request: Request) -> dict[str, Any]:
        member = writable_member(request, member_id)
        members: Members = app.state.engine.members
        return await members.update(member, None)

    @app.get("/avatars/{filename}")
    async def get_avatar(filename: str) -> Response:
        members: Members = app.state.engine.members
        image = await members.read_image(filename)
        if image is None:
            raise HTTPException(404, "unknown avatar")
        data, media_type = image
        return Response(
            data,
            media_type=media_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "public, max-age=31536000, immutable",
            },
        )
