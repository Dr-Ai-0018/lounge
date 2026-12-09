"""HTTP and WebSocket surface. The wire protocol is documented in guide/protocol.md."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Any

from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi import Path as PathParam
from fastapi.staticfiles import StaticFiles

from .adapters import AdapterError
from .auth import COOKIE_NAME, SESSION_CLOSE_CODE, Auth, require_credentials, session_digest
from .auth_http import mount_auth, origin_allowed, require_room_origin
from .avatar_http import mount_avatars
from .avatars import Avatars
from .chat import ChatError, ChatService
from .config import LoungeConfig
from .hub import HUMAN_TYPING_TTL, Client, Hub
from .store import Store
from .wake.engine import WakeEngine
from .wake.memory import MemoryError_

log = logging.getLogger(__name__)

TOKEN_ENV = "LOUNGE_TOKEN"
# backend/src/lounge/api.py -> <checkout>/frontend/dist
SOURCE_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"


def token_ok(expected: str | None, given: str | None) -> bool:
    if not expected:
        return True
    return given is not None and hmac.compare_digest(expected.encode(), given.encode())


def create_app(config: LoungeConfig) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with contextlib.closing(Store(config.server.data_dir, config.run_log)) as store:
            if config.auth.enabled:
                await require_credentials(store)
                app.state.auth = Auth(store, config.auth.session_days)
            stale = await store.mark_stale_runs()
            await store.prune_run_traces()
            if stale:
                log.warning(
                    "marked %d wake runs left over from a previous crash as interrupted", stale
                )
            hub = Hub()
            avatars = Avatars(config.server.data_dir, store, hub)
            await avatars.load(config.members)
            app.state.store = store
            app.state.hub = hub
            app.state.avatars = avatars
            chat = ChatService(config, store, hub)
            engine = WakeEngine(config, store, hub, chat)
            try:
                await engine.load_room_state()
                chat.listeners.append(engine)
                app.state.chat = chat
                app.state.engine = engine
                yield
            finally:
                await engine.close()
                hub.close()

    app = FastAPI(title="Lounge", lifespan=lifespan, docs_url=None, redoc_url=None)
    if config.auth.enabled:
        mount_auth(app, config)
    mount_avatars(app, config)

    @app.get("/api/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/runs/{run_id}/trace")
    async def run_trace(run_id: Annotated[int, PathParam(ge=1, le=2**63 - 1)]) -> Response:
        headers = {"Cache-Control": "no-store"}
        if not config.auth.enabled:
            return Response(status_code=403, headers=headers)
        store: Store = app.state.store
        trace = await store.run_trace(run_id)
        if trace is None:
            return Response(status_code=404, headers=headers)
        return Response(
            json.dumps(trace, separators=(",", ":")),
            media_type="application/json",
            headers=headers,
        )

    @app.post("/api/members/{member_id}/consolidate")
    async def consolidate(member_id: str, day: date, request: Request) -> dict[str, str]:
        require_room_origin(request, config)
        agent = config.member(member_id)
        if agent is None or not agent.rhythm.consolidate:
            raise HTTPException(404, "consolidation is disabled for this member")
        try:
            result = await app.state.engine.consolidate(agent, day)
        except MemoryError_ as exc:
            raise HTTPException(409, str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(504, "consolidation timed out") from exc
        except (AdapterError, OSError) as exc:
            log.exception("consolidation failed for %s", member_id)
            raise HTTPException(502, "consolidation failed") from exc
        return {"status": result, "day": day.isoformat()}

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        if not origin_allowed(ws.headers.get("origin"), ws.headers.get("host")):
            log.warning("rejected websocket from origin %r", ws.headers.get("origin"))
            await ws.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        can_send = None
        if config.auth.enabled:
            auth: Auth = app.state.auth
            digest = session_digest(ws.cookies.get(COOKIE_NAME))

            async def session_valid() -> bool:
                return await auth.session_expiry(digest) is not None

            can_send = session_valid
            if not await session_valid():
                await ws.accept()
                await ws.close(code=SESSION_CLOSE_CODE)
                return
        elif not token_ok(os.environ.get(TOKEN_ENV), ws.query_params.get("token")):
            await ws.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        hub: Hub = app.state.hub
        store: Store = app.state.store
        engine: WakeEngine = app.state.engine
        me = config.human.id
        page = config.limits.history_page_size

        await ws.accept()
        # Register first so nothing that happens from here on is missed; the client's queue
        # holds those events until the snapshot below has been sent.
        client = hub.join(ws, me)
        avatars: Avatars = app.state.avatars
        # Capture members before yielding so queued updates follow this view in order.
        members = [avatars.member_view(member) for member in config.members]
        writer: asyncio.Task[None] | None = None
        try:
            recent = await store.messages_before(None, page + 1)
            shown = recent[-page:]
            stats = await engine.stats_snapshot()
            snapshot = {
                "type": "snapshot",
                "me": me,
                "room": engine.room_view(),
                "members": members,
                "online": hub.online(),
                "typing": hub.typing(),
                "activity": hub.activity(),
                **stats,
                "messages": [m.to_dict() for m in shown],
                "has_more": len(recent) > page,
            }
            writer = asyncio.create_task(
                client.pump(snapshot, shown[-1].id if shown else 0, can_send=can_send)
            )
            while not client.dead:
                event = await ws.receive_json()
                if can_send is not None and not await can_send():
                    if not client.dead:
                        client.dead = True
                        await ws.close(code=SESSION_CLOSE_CODE)
                    break
                if can_send is not None and client.dead:
                    break
                await handle_client_event(client, event, me)
        except WebSocketDisconnect:
            pass
        except ValueError:
            # receive_json raises on non-JSON frames; treat it as a broken client.
            with contextlib.suppress(Exception):
                await ws.close(code=status.WS_1003_UNSUPPORTED_DATA)
        finally:
            hub.leave(client)
            if writer is not None:
                writer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await writer

    async def handle_client_event(client: Client, event: Any, me: str) -> None:
        hub: Hub = app.state.hub
        chat: ChatService = app.state.chat
        store: Store = app.state.store
        engine: WakeEngine = app.state.engine
        if not isinstance(event, dict):
            send_error(client, "bad_event", "event must be a JSON object")
            return
        kind = event.get("type")
        if kind == "message.send":
            body, reply_to = event.get("body"), event.get("reply_to")
            if not isinstance(body, str) or not (reply_to is None or type(reply_to) is int):
                send_error(client, "bad_event", "message.send needs a string body")
                return
            hub.set_typing(me, False)
            try:
                await chat.post(
                    me, body, reply_to, extra_event={"client_id": event.get("client_id")}
                )
            except ChatError as exc:
                send_error(client, "rejected", str(exc), event.get("client_id"))
        elif kind == "reaction.toggle":
            message_id, emoji = event.get("message_id"), event.get("emoji")
            if type(message_id) is not int or not isinstance(emoji, str):
                send_error(
                    client, "bad_event", "reaction.toggle needs integer message_id and emoji"
                )
                return
            try:
                await chat.react(me, message_id, emoji, toggle=True)
            except ChatError as exc:
                send_error(client, "rejected", str(exc))
        elif kind == "typing":
            hub.set_typing(me, bool(event.get("on")), ttl=HUMAN_TYPING_TTL)
        elif kind == "room.quiet":
            quiet = event.get("quiet")
            if not isinstance(quiet, bool):
                send_error(client, "bad_event", "room.quiet needs a boolean quiet")
                return
            await engine.set_quiet(quiet)
        elif kind in ("agent.stop", "agent.wake", "runs.list"):
            member_id = event.get("member_id")
            if not isinstance(member_id, str):
                send_error(client, "bad_event", f"{kind} needs a string member_id")
                return
            member = config.member(member_id)
            if member is None or member.kind != "agent":
                send_error(client, "rejected", f"{member_id!r} is not an agent")
                return
            if kind == "agent.stop":
                await engine.stop(member_id)
            elif kind == "agent.wake":
                try:
                    await engine.wake(member_id)
                except AdapterError as exc:
                    send_error(client, "rejected", str(exc))
            else:
                runs = await store.recent_runs(member_id, 10, include_keepalive=False)
                client.push({"type": "runs", "member_id": member_id, "runs": runs})
        elif kind == "history.before":
            before = event.get("before_id")
            if type(before) is not int:
                send_error(client, "bad_event", "history.before needs an integer before_id")
                return
            page = config.limits.history_page_size
            rows = await store.messages_before(before, page + 1)
            client.push(
                {
                    "type": "history",
                    "messages": [m.to_dict() for m in rows[-page:]],
                    "has_more": len(rows) > page,
                }
            )
        else:
            send_error(client, "bad_event", f"unknown event type {kind!r}")

    def send_error(client: Client, code: str, message: str, client_id: Any = None) -> None:
        client.push({"type": "error", "code": code, "message": message, "client_id": client_id})

    static = config.server.static_dir or SOURCE_DIST
    if (static / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static, html=True), name="frontend")
    else:
        log.info("no built frontend at %s; serving the API only", static)

    return app
