import asyncio
import base64
import hashlib
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_api import recv_until

from lounge import auth, auth_http
from lounge.api import create_app
from lounge.auth import COOKIE_NAME, hash_password, matching_counter, totp_code, verify_password
from lounge.avatars import MAX_IMAGE_BYTES
from lounge.cli import main
from lounge.config import ConfigError, LoungeConfig, MemberConfig, load_config
from lounge.store import Store

KEY = b"12345678901234567890"
SECRET = base64.b32encode(KEY).decode()
PASSWORD = "客厅的密码"
HOST = "https://lounge.test"
SOCKET = "wss://lounge.test/ws"
ORIGIN = {"origin": HOST}
AVATAR = "/api/members/alex/avatar"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jLZsAAAAASUVORK5CYII="
)


@pytest.fixture(scope="module")
def password_hash():
    return hash_password(PASSWORD)


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(epoch=2_000_000_010.0, steady=30_000.0)
    replacement = SimpleNamespace(time=lambda: clock.epoch, monotonic=lambda: clock.steady)
    monkeypatch.setattr(auth, "time", replacement)
    monkeypatch.setattr(auth_http, "time", replacement)
    return clock


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "lounge.toml"
    path.write_text(
        """
[room]
name = "晚萤 & 客厅"
[auth]
enabled = true
session_days = 2
trusted_proxies = ["127.0.0.1", "::1"]
[[members]]
id = "alex"
display_name = "Alex"
kind = "human"
""",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def config(config_path, password_hash):
    cfg = load_config(config_path)
    with closing(Store(cfg.server.data_dir)) as store:
        asyncio.run(store.set_password(password_hash))
        asyncio.run(store.set_totp(SECRET))
    return cfg


@pytest.fixture
def client(config, clock):
    with TestClient(create_app(config), base_url=HOST, client=("127.0.0.1", 3456)) as client:
        yield client


def login(client, clock, *, password=PASSWORD, code=None, headers=ORIGIN):
    if code is None:
        code = totp_code(KEY, int(clock.epoch // 30))
    return client.post("/api/login", json={"password": password, "code": code}, headers=headers)


def test_consolidation_requires_login_origin_and_opt_in(config, clock, tmp_path):
    agent = MemberConfig.model_validate(
        {
            "id": "willow",
            "display_name": "Willow",
            "kind": "agent",
            "adapter": {"type": "codex_cli"},
            "memory": {"dir": tmp_path / "memory"},
            "rhythm": {"session": "daily", "consolidate": True},
        }
    )
    config = config.model_copy(update={"members": [*config.members, agent]})
    day = datetime.now(UTC).date().isoformat()
    endpoint = f"/api/members/willow/consolidate?day={day}"
    with TestClient(create_app(config), base_url=HOST, client=("127.0.0.1", 3456)) as client:
        assert client.post(endpoint, headers=ORIGIN).status_code == 401
        assert login(client, clock).status_code == 204
        assert client.post(endpoint).status_code == 403
        assert client.post(endpoint, headers={"origin": "https://other.test"}).status_code == 403
        assert client.post(endpoint.replace("willow", "alex"), headers=ORIGIN).status_code == 404
        assert client.post(endpoint.replace(day, "invalid"), headers=ORIGIN).status_code == 422
        result = client.post(endpoint, headers=ORIGIN)
        assert result.status_code == 200
        assert result.json() == {"status": "no_chat", "day": day}


def test_avatar_mutations_require_login_and_origin(client, clock):
    for method in ("PUT", "DELETE"):
        assert client.request(method, AVATAR, headers=ORIGIN).status_code == 401
    assert login(client, clock).status_code == 204
    for method in ("PUT", "DELETE"):
        assert client.request(method, AVATAR).status_code == 403
        assert (
            client.request(method, AVATAR, headers={"origin": "https://other.test"}).status_code
            == 403
        )
        assert (
            client.request(method, AVATAR.replace("alex", "unknown"), headers=ORIGIN).status_code
            == 404
        )


def test_avatar_persistence_cleanup_and_broadcast(config, clock):
    agent = MemberConfig(
        id="willow",
        display_name="Willow",
        kind="agent",
        adapter={"type": "command", "argv": ["cat"]},
        avatar_emoji="🌙",
    )
    config = config.model_copy(update={"members": [*config.members, agent]})
    endpoint = AVATAR.replace("alex", "willow")
    with TestClient(create_app(config), base_url=HOST) as client:
        assert login(client, clock).status_code == 204
        with (
            client.websocket_connect(SOCKET, headers=dict(ORIGIN)) as first,
            client.websocket_connect(SOCKET, headers=dict(ORIGIN)) as second,
        ):
            for socket in (first, second):
                members = recv_until(socket, "snapshot")["members"]
                assert [m["avatar"] for m in members] == [None, {"type": "emoji", "emoji": "🌙"}]
            response = client.put(
                endpoint, headers={**ORIGIN, "Content-Type": "image/gif"}, content=PNG
            )
            assert response.status_code == 200
            member = response.json()
            filename = f"willow-{hashlib.sha256(PNG).hexdigest()}.png"
            url = f"/avatars/{filename}"
            assert member == {
                "id": "willow",
                "display_name": "Willow",
                "kind": "agent",
                "color": None,
                "avatar": {"type": "image", "url": url},
                "status": None,
            }
            for socket in (first, second):
                assert recv_until(socket, "member.updated") == {
                    "type": "member.updated",
                    "member": member,
                }
        session = client.cookies[COOKIE_NAME]

    with TestClient(create_app(config), base_url=HOST) as client:
        image = client.get(url)
        assert image.status_code == 200 and image.content == PNG
        assert image.headers["content-type"] == "image/png"
        assert image.headers["x-content-type-options"] == "nosniff"
        assert image.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert client.get("/avatars/lounge.db").status_code == 404
        assert client.get("/avatars/%2e%2e%2flounge.db").status_code == 404
        client.cookies.set(COOKIE_NAME, session, domain="lounge.test", path="/")
        with client.websocket_connect(SOCKET, headers=dict(ORIGIN)) as socket:
            assert recv_until(socket, "snapshot")["members"][1] == member
            replacement = client.put(endpoint, headers=ORIGIN, content=PNG + b"different")
            next_url = replacement.json()["avatar"]["url"]
            assert next_url != url and client.get(url).status_code == 404
            assert recv_until(socket, "member.updated")["member"] == replacement.json()
            same = client.put(endpoint, headers=ORIGIN, content=PNG + b"different")
            assert same.json() == replacement.json() and client.get(next_url).status_code == 200
            assert recv_until(socket, "member.updated")["member"] == same.json()
            emoji = client.put(endpoint, headers=ORIGIN, json={"emoji": "👩🏽‍💻"})
            assert emoji.json()["avatar"] == {"type": "emoji", "emoji": "👩🏽‍💻"}
            assert recv_until(socket, "member.updated")["member"] == emoji.json()
            assert client.get(next_url).status_code == 404
            assert not list((config.server.data_dir / "avatars").iterdir())
            assert client.put(AVATAR, headers=ORIGIN, json={"emoji": "🇨🇳"}).status_code == 200
            assert recv_until(socket, "member.updated")["member"]["id"] == "alex"

    with TestClient(create_app(config), base_url=HOST) as client:
        client.cookies.set(COOKIE_NAME, session, domain="lounge.test", path="/")
        with client.websocket_connect(SOCKET, headers=dict(ORIGIN)) as socket:
            assert recv_until(socket, "snapshot")["members"][1] == emoji.json()
            for path, expected in [(endpoint, {"type": "emoji", "emoji": "🌙"}), (AVATAR, None)]:
                restored = client.delete(path, headers=ORIGIN)
                assert restored.status_code == 200 and restored.json()["avatar"] == expected
                assert recv_until(socket, "member.updated")["member"] == restored.json()


def test_avatar_upload_formats_and_streaming_limit(client, clock):
    assert login(client, clock).status_code == 204
    for body, media_type in (
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
        (b"RIFF\x12\x00\x00\x00WEBPVP8X", "image/webp"),
    ):
        response = client.put(
            AVATAR, headers={**ORIGIN, "Content-Type": "application/json"}, content=body
        )
        assert response.status_code == 200
        image = client.get(response.json()["avatar"]["url"])
        assert image.headers["content-type"] == media_type and image.content == body
    for body in (b"", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"RIFF1234WEBPxxxx"):
        assert (
            client.put(
                AVATAR, headers={**ORIGIN, "Content-Type": "image/png"}, content=body
            ).status_code
            == 415
        )

    exact = PNG.ljust(MAX_IMAGE_BYTES, b"\x00")
    response = client.put(AVATAR, headers=ORIGIN, content=exact)
    assert response.status_code == 200
    oversized = iter((exact[:512], exact[512:], b"!"))
    assert client.put(AVATAR, headers=ORIGIN, content=oversized).status_code == 413
    assert client.get(response.json()["avatar"]["url"]).content == exact


def test_avatar_emoji_validation(client, clock):
    assert login(client, clock).status_code == 204
    for value in (
        "",
        "hello",
        "🌙🌙",
        "🌙 ",
        "👩\u200d",
        "\u200d",
        "\ud800",
        "👩" + "\u200d👩" * 16,
        1,
    ):
        body = json.dumps({"emoji": value}).encode()
        response = client.put(
            AVATAR, headers={**ORIGIN, "Content-Type": "application/json"}, content=body
        )
        assert response.status_code == 422, value
    for value in ("❤️", "👨‍👩‍👧‍👦", "🇨🇳", "1️⃣", "🏳️‍🌈", "👍🏽"):
        response = client.put(AVATAR, headers=ORIGIN, json={"emoji": value})
        assert response.json()["avatar"]["emoji"] == value


def test_concurrent_avatar_replacements_keep_last_broadcast_image(client, clock, config):
    assert login(client, clock).status_code == 204

    def upload(suffix):
        return client.put(AVATAR, headers=ORIGIN, content=PNG + suffix).json()

    with client.websocket_connect(SOCKET, headers=dict(ORIGIN)) as socket:
        recv_until(socket, "snapshot")
        with ThreadPoolExecutor(max_workers=2) as executor:
            uploads = list(executor.map(upload, (b"first", b"second")))
        updates = [recv_until(socket, "member.updated")["member"] for _ in uploads]
        assert all(member in updates for member in uploads)
        older, current = [member["avatar"]["url"] for member in updates]
        assert client.get(older).status_code == 404
        assert client.get(current).status_code == 200
        assert [path.name for path in (config.server.data_dir / "avatars").iterdir()] == [
            current.rsplit("/", 1)[1]
        ]


def test_failed_avatar_write_keeps_previous_image(client, clock, config, monkeypatch):
    assert login(client, clock).status_code == 204
    first = client.put(AVATAR, headers=ORIGIN, content=PNG).json()
    current = first["avatar"]["url"]

    async def fail_state_write(key, value):
        raise sqlite3.OperationalError("simulated state write failure")

    with monkeypatch.context() as patch:
        patch.setattr(client.app.state.store, "set_state", fail_state_write)
        with pytest.raises(sqlite3.OperationalError):
            client.put(AVATAR, headers=ORIGIN, content=PNG + b"replacement")

    assert client.get(current).content == PNG
    directory = config.server.data_dir / "avatars"
    assert [path.name for path in directory.iterdir()] == [current.rsplit("/", 1)[1]]
    assert client.delete(AVATAR, headers=ORIGIN).json()["avatar"] is None
    assert not list(directory.iterdir())


def test_password_hash_and_verification(password_hash):
    assert PASSWORD.encode() not in password_hash
    assert len(password_hash) == 48
    assert hash_password(PASSWORD) != password_hash
    assert verify_password(PASSWORD, password_hash)
    assert not verify_password(PASSWORD + "x", password_hash)
    assert not verify_password("\ud800", password_hash)


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (59, "94287082"),
        (1111111109, "07081804"),
        (1111111111, "14050471"),
        (1234567890, "89005924"),
        (2000000000, "69279037"),
        (20000000000, "65353130"),
    ],
)
def test_rfc6238_sha1_vectors(timestamp, expected):
    counter = timestamp // 30
    assert totp_code(KEY, counter, digits=8) == expected
    assert totp_code(KEY, counter) == expected[-6:]


@pytest.mark.parametrize("offset", [-2, -1, 0, 1, 2])
def test_totp_window(offset):
    counter = 123456
    code = totp_code(KEY, counter + offset)
    expected = counter + offset if abs(offset) <= 1 else None
    assert matching_counter(SECRET, code, counter * 30 + 29) == expected


def test_login_cookie_session_and_api_guard(client, config, clock):
    assert client.get("/api/session").status_code == 401
    assert client.get("/api/health").status_code == 401
    assert client.get("/api/missing").status_code == 401
    response = login(client, clock)
    assert response.status_code == 204
    assert not response.content
    token = response.cookies[COOKIE_NAME]
    assert len(base64.urlsafe_b64decode(token + "=")) == 32
    cookie = response.headers["set-cookie"].lower().split("; ")
    assert set(cookie[1:]) == {"httponly", "secure", "samesite=strict", "path=/", "max-age=172800"}
    with closing(sqlite3.connect(config.server.data_dir / "lounge.db")) as db:
        assert db.execute("SELECT token_hash, expires_at FROM auth_sessions").fetchall() == [
            (hashlib.sha256(token.encode()).digest(), clock.epoch + 172800)
        ]

    assert client.get("/api/health").json() == {"ok": True}
    result = client.get("/api/session")
    assert result.status_code == 200
    assert result.json() == {
        "me": "alex",
        "expires_at": datetime.fromtimestamp(clock.epoch + 172800, UTC).isoformat(),
    }


def test_run_trace_requires_login_and_uses_run_id(config, clock):
    agent = MemberConfig.model_validate(
        {
            "id": "willow",
            "display_name": "Willow",
            "kind": "agent",
            "adapter": {
                "type": "command",
                "argv": [sys.executable, "-I", "-c", "input(); print('hello')"],
            },
        }
    )
    config = config.model_copy(update={"members": [*config.members, agent]})
    with closing(Store(config.server.data_dir)) as store:
        legacy_id = asyncio.run(store.start_run("willow", "human", "2026-12-08"))
        asyncio.run(store.finish_run(legacy_id, "pass"))

    with TestClient(create_app(config), base_url=HOST, client=("127.0.0.1", 3456)) as client:
        assert client.get(f"/api/runs/{legacy_id}/trace").status_code == 401
        assert login(client, clock).status_code == 204
        with client.websocket_connect(SOCKET) as ws:
            assert ws.receive_json()["type"] == "snapshot"
            ws.send_json({"type": "agent.wake", "member_id": "willow"})
            while ws.receive_json()["type"] != "agent.stats":
                pass
            ws.send_json({"type": "runs.list", "member_id": "willow"})
            runs = ws.receive_json()
            assert runs["type"] == "runs"
            run_id = runs["runs"][0]["id"]

        url = f"/api/runs/{run_id}/trace"
        response = client.get(url)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        trace = response.json()
        assert trace["run"] == {**runs["runs"][0], "agent_id": "willow"}
        generate, deliver = trace["steps"]
        assert "Willow" in generate["prompt"]
        assert generate["events"][0]["data"] == {"type": "stdout", "text": "hello\n"}
        assert deliver["events"][0]["data"] == {
            "type": "message",
            "message_id": trace["run"]["message_id"],
        }
        assert client.get(f"/api/runs/{legacy_id}/trace").status_code == 404
        assert client.get(f"/api/runs/{run_id + 1}/trace").status_code == 404
        assert client.get("/api/runs/0/trace").status_code == 422
        assert client.post("/api/logout", headers=ORIGIN).status_code == 204
        assert client.get(url).status_code == 401


def test_public_static_and_insecure_local_cookie(config, clock, tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("Login page")
    (dist / "assets" / "app.js").write_text("/* bundle */")
    data = config.model_dump()
    data["server"]["static_dir"] = dist
    data["auth"]["secure_cookie"] = False
    cfg = LoungeConfig.model_validate(data)
    with TestClient(create_app(cfg)) as client:
        assert client.get("/").text == "Login page"
        assert client.get("/assets/app.js").status_code == 200
        response = login(client, clock, headers={"origin": "http://testserver"})
        assert response.status_code == 204
        assert "secure" not in response.headers["set-cookie"].lower()
        assert client.get("/api/session").status_code == 200


def test_api_guard_with_asgi_root_path(config):
    with TestClient(create_app(config), base_url=HOST, root_path="/lounge") as client:
        assert client.get("/lounge/api/health").status_code == 401
        assert client.post("/lounge/api/logout", headers=ORIGIN).status_code == 204


def test_invalid_credentials_and_totp_replay(client, config, clock):
    code = totp_code(KEY, int(clock.epoch // 30))
    wrong_code = f"{(int(code) + 1) % 1_000_000:06d}"
    for response in (
        login(client, clock, password="wrong"),
        login(client, clock, code=wrong_code),
        client.post("/api/login", json={"password": PASSWORD, "code": 123456}, headers=ORIGIN),
    ):
        assert response.status_code == 401
        assert response.json() == {"error": "invalid"}
        assert "set-cookie" not in response.headers
    assert login(client, clock).status_code == 204
    clock.epoch += 30
    with TestClient(create_app(config), base_url=HOST) as restarted:
        assert login(restarted, clock, code=code).status_code == 401
        assert login(restarted, clock).status_code == 204


def test_session_creation_is_atomic_across_connections(config):
    async def run():
        with (
            closing(Store(config.server.data_dir)) as first,
            closing(Store(config.server.data_dir)) as second,
        ):
            credentials = await first.credentials()
            digests = [hashlib.sha256(value).digest() for value in (b"one", b"two")]
            results = await asyncio.gather(
                *(
                    store.open_session(credentials, 42, digest, 1260, 1320)
                    for store, digest in zip((first, second), digests, strict=True)
                )
            )
            assert sorted(results) == [False, True]
            digest = digests[results.index(True)]
            assert await second.session_expiry(digest, 1260) == 1320
            await second.set_password(hash_password("replacement password"))
            assert await first.session_expiry(digest, 1260) is None
            assert not await first.open_session(credentials, 43, digest, 1290, 1350)

    asyncio.run(run())


def test_future_totp_consumes_earlier_steps(client, clock):
    future = totp_code(KEY, int(clock.epoch // 30) + 1)
    assert login(client, clock, code=future).status_code == 204
    assert login(client, clock).status_code == 401
    clock.epoch += 30
    assert login(client, clock).status_code == 401
    clock.epoch += 30
    assert login(client, clock).status_code == 204


@pytest.mark.parametrize("name", ["login", "logout", "logout-all"])
@pytest.mark.parametrize("origin", [None, "https://evil.test", "https://lounge.test:8443"])
def test_post_requires_matching_origin(client, name, origin):
    headers = {"origin": origin} if origin else {}
    assert client.post(f"/api/{name}", headers=headers).status_code == 403


def test_origin_checked_first_and_token_ignored(client, clock, monkeypatch):
    monkeypatch.setenv("LOUNGE_TOKEN", "legacy")
    with (
        pytest.raises(WebSocketDisconnect) as error,
        client.websocket_connect(f"{SOCKET}?token=legacy", headers={"origin": "https://evil.test"}),
    ):
        pass
    assert error.value.code == 1008
    with (
        pytest.raises(WebSocketDisconnect) as error,
        client.websocket_connect(f"{SOCKET}?token=legacy", headers=dict(ORIGIN)) as ws,
    ):
        ws.receive_json()
    assert error.value.code == 4401
    assert login(client, clock).status_code == 204
    with client.websocket_connect(f"{SOCKET}?token=wrong", headers=dict(ORIGIN)) as ws:
        assert ws.receive_json()["me"] == "alex"


def test_expired_session(client, clock):
    assert login(client, clock).status_code == 204
    clock.epoch += 172800
    assert client.get("/api/session").status_code == 401
    assert client.get("/api/health").status_code == 401
    assert client.post("/api/logout-all", headers=ORIGIN).status_code == 401
    with (
        pytest.raises(WebSocketDisconnect) as error,
        client.websocket_connect(SOCKET, headers=dict(ORIGIN)) as ws,
    ):
        ws.receive_json()
    assert error.value.code == 4401


def test_logout_and_logout_all(client, clock):
    assert client.post("/api/logout-all", headers=ORIGIN).status_code == 401
    assert client.post("/api/logout", headers=ORIGIN).status_code == 204
    first = login(client, clock).cookies[COOKIE_NAME]
    clock.epoch += 30
    second = login(client, clock).cookies[COOKIE_NAME]
    assert first != second
    with client.websocket_connect(SOCKET, headers=dict(ORIGIN)) as ws:
        assert ws.receive_json()["type"] == "snapshot"
        assert ws.receive_json() == {"type": "presence", "online": ["alex"]}
        response = client.post("/api/logout", headers=ORIGIN)
        assert response.status_code == 204
        assert "Max-Age=0" in response.headers["set-cookie"]
        assert client.get("/api/session").status_code == 401
        ws.send_json({"type": "history.before", "before_id": 1})
        with pytest.raises(WebSocketDisconnect) as error:
            ws.receive_json()
        assert error.value.code == 4401

    client.cookies.set(COOKIE_NAME, first, domain="lounge.test", path="/")
    assert client.get("/api/session").status_code == 200
    client.cookies.clear()
    clock.epoch += 30
    third = login(client, clock).cookies[COOKIE_NAME]
    with client.websocket_connect(SOCKET, headers=dict(ORIGIN)) as ws:
        assert ws.receive_json()["type"] == "snapshot"
        assert ws.receive_json() == {"type": "presence", "online": ["alex"]}
        assert client.post("/api/logout-all", headers=ORIGIN).status_code == 204
        hub = client.app.state.hub
        client.portal.call(hub.broadcast, {"type": "test"})
        with pytest.raises(WebSocketDisconnect) as error:
            ws.receive_json()
        assert error.value.code == 4401
    for token in (first, second, third):
        client.cookies.set(COOKIE_NAME, token, domain="lounge.test", path="/")
        assert client.get("/api/session").status_code == 401


def test_ip_lock_and_rightmost_untrusted_proxy(client, clock, caplog):
    for attempt in range(5):
        headers = {**ORIGIN, "x-forwarded-for": f"198.51.100.{attempt}, 192.0.2.10, ::1"}
        assert login(client, clock, password="private-attempt", headers=headers).status_code == 401
    locked = login(client, clock, headers=headers)
    assert locked.status_code == 429
    assert locked.json() == {"error": "locked", "retry_after": 900}
    assert locked.headers["retry-after"] == "900"
    clock.steady += 899.2
    assert login(client, clock, headers=headers).json()["retry_after"] == 1
    other_ip = {**ORIGIN, "x-forwarded-for": "192.0.2.11"}
    assert login(client, clock, headers=other_ip).status_code == 204
    clock.steady += 0.8
    clock.epoch += 30
    assert login(client, clock, headers=headers).status_code == 204
    assert "IP login lock triggered from 192.0.2.10" in caplog.text
    assert "private-attempt" not in caplog.text


def test_untrusted_peer_cannot_spoof_xff(config, clock):
    with TestClient(create_app(config), base_url=HOST, client=("192.0.2.10", 3456)) as client:
        for attempt in range(5):
            headers = {**ORIGIN, "x-forwarded-for": f"198.51.100.{attempt}"}
            assert login(client, clock, password="wrong", headers=headers).status_code == 401
        assert login(client, clock, headers=ORIGIN).status_code == 429


def test_global_lock_across_ips(client, clock, caplog):
    for attempt in range(20):
        headers = {**ORIGIN, "x-forwarded-for": f"192.0.2.{attempt + 1}"}
        assert login(client, clock, password="wrong", headers=headers).status_code == 401
    new_ip = {**ORIGIN, "x-forwarded-for": "198.51.100.1"}
    clock.steady += 60
    locked = login(client, clock, headers=new_ip)
    assert locked.status_code == 429
    assert locked.json() == {"error": "locked", "retry_after": 840}
    clock.steady += 840
    assert login(client, clock, headers=new_ip).status_code == 204
    assert "room login lock triggered from 192.0.2.20" in caplog.text


@pytest.mark.parametrize("initial", [None, "passwd", "totp"])
def test_auth_enabled_requires_both_commands(config_path, initial, monkeypatch, capsys):
    monkeypatch.setattr("getpass.getpass", lambda _: PASSWORD)
    args = ["--config", str(config_path)]
    if initial:
        assert main([*args, initial]) == 0
    assert main([*args, "check"]) == 2
    assert "requires both" in capsys.readouterr().err
    with (
        pytest.raises(ConfigError, match="requires both"),
        TestClient(create_app(load_config(config_path))),
    ):
        pass


@pytest.mark.parametrize("command", ["passwd", "totp"])
def test_cli_rotation_ends_sessions(client, clock, config_path, monkeypatch, capsys, command):
    first = login(client, clock).cookies[COOKIE_NAME]
    clock.epoch += 30
    assert login(client, clock).status_code == 204
    prompts = []

    def getpass(prompt):
        prompts.append(prompt)
        return "replacement password"

    monkeypatch.setattr("getpass.getpass", getpass)
    args = ["--config", str(config_path)]
    assert main([*args, command]) == 0
    if command == "passwd":
        assert len(prompts) == 2
        assert login(client, clock, password="replacement password").status_code == 401
        clock.epoch += 30
        assert login(client, clock, password=PASSWORD).status_code == 401
    else:
        secret, uri = capsys.readouterr().out.splitlines()
        assert secret != SECRET
        parsed = urlsplit(uri)
        assert (parsed.scheme, parsed.netloc, unquote(parsed.path)) == (
            "otpauth",
            "totp",
            "/晚萤 & 客厅:alex",
        )
        assert parse_qs(parsed.query) == {
            "issuer": ["晚萤 & 客厅"],
            "secret": [secret],
            "algorithm": ["SHA1"],
            "digits": ["6"],
            "period": ["30"],
        }
    assert client.get("/api/session").status_code == 401
    client.cookies.clear()
    client.cookies.set(COOKIE_NAME, first, domain="lounge.test", path="/")
    assert client.get("/api/session").status_code == 401
    if command == "passwd":
        assert login(client, clock, password="replacement password").status_code == 204
    else:
        code = totp_code(base64.b32decode(secret), int(clock.epoch // 30))
        assert login(client, clock, code=code).status_code == 204
    assert main([*args, "check"]) == 0


def test_disabled_auth_preserves_api_and_legacy_token(config_path, monkeypatch):
    config_path.write_text(config_path.read_text().replace("enabled = true", "enabled = false"))
    cfg = load_config(config_path)
    assert main(["--config", str(config_path), "check"]) == 0
    assert not cfg.server.data_dir.exists()
    monkeypatch.setenv("LOUNGE_TOKEN", "legacy")
    with TestClient(create_app(cfg)) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/session").status_code == 404
        # 405 when a built frontend is mounted at "/".
        assert client.post("/api/login").status_code in (404, 405)
        with (
            pytest.raises(WebSocketDisconnect) as error,
            client.websocket_connect("/ws"),
        ):
            pass
        assert error.value.code == 1008
        with client.websocket_connect("/ws?token=legacy") as ws:
            assert ws.receive_json()["me"] == "alex"


def test_trusted_proxies_default_to_loopback():
    from starlette.requests import Request

    from lounge.auth_http import client_ip

    config = LoungeConfig.model_validate(
        {
            "server": {"data_dir": "/tmp/unused"},
            "auth": {"enabled": True},
            "members": [{"id": "a", "display_name": "A", "kind": "human"}],
        }
    )
    request = Request(
        {
            "type": "http",
            "client": ("127.0.0.1", 5000),
            "headers": [(b"x-forwarded-for", b"8.8.4.4")],
        }
    )
    assert client_ip(request, config) == "8.8.4.4"
