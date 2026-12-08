"""HTTP endpoints and request checks for the room login."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv6Address, ip_address
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path
from starlette.requests import ClientDisconnect

from .auth import COOKIE_NAME, Auth, session_digest
from .config import LoungeConfig


def origin_allowed(origin: str | None, host: str | None) -> bool:
    # Browsers send Origin on WebSocket handshakes. Non-browser clients may omit it.
    if origin is None:
        return True
    if not host:
        return False
    try:
        return urlsplit(origin).netloc.lower() == host.lower()
    except ValueError:
        return False


def require_room_origin(request: Request, config: LoungeConfig) -> None:
    origin = request.headers.get("origin")
    if (
        not config.auth.enabled
        or not origin
        or not origin_allowed(origin, request.headers.get("host"))
    ):
        raise HTTPException(403, "room login and a same-origin request are required")


def client_ip(request: Request, config: LoungeConfig) -> str:
    def parse(value: str) -> IPv4Address | IPv6Address:
        address = ip_address(value.strip())
        if isinstance(address, IPv6Address):
            return address.ipv4_mapped or IPv6Address(address.packed)
        return address

    peer_host = request.client.host if request.client else "unknown"
    try:
        peer = parse(peer_host)
    except ValueError:
        return "unknown"
    trusted = {parse(str(address)) for address in config.auth.trusted_proxies}
    if peer not in trusted:
        return str(peer)
    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    if forwarded:
        for value in reversed(forwarded.split(",")):
            try:
                address = parse(value)
            except ValueError:
                break
            if address not in trusted:
                return str(address)
    return str(peer)


def mount_auth(app: FastAPI, config: LoungeConfig) -> None:
    public = {
        ("GET", "/api/session"),
        ("POST", "/api/login"),
        ("POST", "/api/logout"),
        ("POST", "/api/logout-all"),
    }
    secure = config.auth.secure_cookie

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = get_route_path(request.scope)
        endpoint = (request.method, path)
        if endpoint in public:
            if request.method == "POST":
                origin = request.headers.get("origin")
                if not origin or not origin_allowed(origin, request.headers.get("host")):
                    return Response(status_code=403)
        elif path.startswith("/api/"):
            auth: Auth = request.app.state.auth
            if await auth.session_expiry(session_digest(request.cookies.get(COOKIE_NAME))) is None:
                return Response(status_code=401)
        return await call_next(request)

    @app.get("/api/session")
    async def session(request: Request):
        auth: Auth = request.app.state.auth
        expires = await auth.session_expiry(session_digest(request.cookies.get(COOKIE_NAME)))
        if expires is None:
            return Response(status_code=401)
        return JSONResponse(
            {"me": config.human.id, "expires_at": datetime.fromtimestamp(expires, UTC).isoformat()},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/login")
    async def login(request: Request):
        auth: Auth = request.app.state.auth
        try:
            body = await request.json()
        except (ValueError, RecursionError, ClientDisconnect):
            body = None
        if not isinstance(body, dict):
            body = {}
        password, code = body.get("password"), body.get("code")
        token, retry = await auth.login(
            client_ip(request, config),
            password if isinstance(password, str) else "",
            code if isinstance(code, str) else "",
        )
        if retry:
            return JSONResponse(
                {"error": "locked", "retry_after": retry},
                status_code=429,
                headers={"Retry-After": str(retry)},
            )
        if token is None:
            return JSONResponse({"error": "invalid"}, status_code=401)
        response = Response(status_code=204)
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=auth.max_age,
            httponly=True,
            secure=secure,
            samesite="strict",
        )
        return response

    def signed_out() -> Response:
        response = Response(status_code=204)
        response.delete_cookie(COOKIE_NAME, httponly=True, secure=secure, samesite="strict")
        return response

    @app.post("/api/logout")
    async def logout(request: Request):
        auth: Auth = request.app.state.auth
        digest = session_digest(request.cookies.get(COOKIE_NAME))
        if digest is not None:
            await auth.store.end_session(digest)
        return signed_out()

    @app.post("/api/logout-all")
    async def logout_all(request: Request):
        auth: Auth = request.app.state.auth
        digest = session_digest(request.cookies.get(COOKIE_NAME))
        if digest is None or not await auth.store.end_all_sessions(digest, time.time()):
            return Response(status_code=401)
        return signed_out()
