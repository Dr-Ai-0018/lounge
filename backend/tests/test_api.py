import sys
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_cli_adapters import fake_exe

from lounge.api import create_app, origin_allowed
from lounge.config import LoungeConfig
from lounge.wake.engine import WakeEngine


def make_config(tmp_path, page=3):
    return LoungeConfig.model_validate(
        {
            "server": {"data_dir": str(tmp_path / "data")},
            "limits": {
                "history_page_size": page,
                "max_message_chars": 50,
                "wake_delay_seconds": [0, 0],
            },
            "members": [
                {"id": "alex", "display_name": "Alex", "kind": "human"},
                {
                    "id": "willow",
                    "display_name": "Willow",
                    "kind": "agent",
                    "adapter": {"type": "command", "argv": ["cat"]},
                },
            ],
        }
    )


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("LOUNGE_TOKEN", raising=False)
    with TestClient(create_app(make_config(tmp_path))) as c:
        yield c


def recv_until(ws, *kinds):
    while True:
        event = ws.receive_json()
        if event["type"] in kinds:
            return event


def test_health(client):
    assert client.get("/api/health").json() == {"ok": True}


def test_run_trace_is_unavailable_without_login_enabled(client):
    assert client.get("/api/runs/1/trace").status_code == 403


def test_avatar_mutations_are_unavailable_without_login_enabled(client):
    for method in ("PUT", "DELETE"):
        response = client.request(
            method, "/api/members/alex/avatar", headers={"origin": "http://testserver"}
        )
        assert response.status_code == 403


def test_snapshot_and_message_fanout(client):
    with client.websocket_connect("/ws") as a, client.websocket_connect("/ws") as b:
        snap = recv_until(a, "snapshot")
        assert snap["me"] == "alex"
        assert [m["id"] for m in snap["members"]] == ["alex", "willow"]
        assert [m["status"] for m in snap["members"]] == [None, None]
        assert snap["messages"] == [] and snap["has_more"] is False
        assert snap["limits"] == {"turns_per_day": 20, "turns_used_today": 0}
        assert snap["schedule"] == {
            "alex": {"online": True, "next_online_at": None},
            "willow": {"online": True, "next_online_at": None},
        }
        assert snap["agents"] == {
            "willow": {
                "runs_today": 0,
                "turns_today": 0,
                "cost_today_usd": None,
                "last_run": None,
            }
        }
        recv_until(b, "snapshot")

        a.send_json({"type": "message.send", "body": "  hi @willow  ", "client_id": "c1"})
        for ws in (a, b):
            ev = recv_until(ws, "message.created")
            assert ev["client_id"] == "c1"
            assert ev["message"]["body"] == "hi @willow"
            assert ev["message"]["author"] == "alex"
            assert ev["message"]["meta"] == {"mentions": ["willow"]}


def test_codex_status_fanout_persistence_and_clear(tmp_path, monkeypatch):
    monkeypatch.delenv("LOUNGE_TOKEN", raising=False)
    executable = fake_exe(
        tmp_path,
        """
prompt = sys.stdin.read()
assert "[[status:…]]" in prompt
if "我现在的状态：未设置。" in prompt:
    reply = "[[status:在翻昨天的聊天]]"
else:
    assert "我现在的状态：「在翻昨天的聊天」。" in prompt
    reply = "翻完啦[[status:]]"
with open(sys.argv[sys.argv.index("-o") + 1], "w", encoding="utf-8") as out:
    out.write(reply)
print(json.dumps({"type": "thread.started", "thread_id": "room-thread"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": reply}}))
print(json.dumps({"type": "turn.completed"}))
""",
    )
    data = make_config(tmp_path).model_dump()
    data["members"][1]["adapter"] = {
        "type": "codex_cli",
        "executable": executable,
        "session_id": "room-thread",
    }
    config = LoungeConfig.model_validate(data)
    wake = {"type": "agent.wake", "member_id": "willow"}
    with (
        TestClient(create_app(config)) as client,
        client.websocket_connect("/ws") as first,
        client.websocket_connect("/ws") as second,
    ):
        initial = recv_until(first, "snapshot")["members"][1]
        recv_until(second, "snapshot")
        first.send_json(wake)
        update = recv_until(first, "member.updated", "agent.stats")
        assert update["type"] == "member.updated", update
        assert recv_until(second, "member.updated", "agent.stats") == update
        saved = update["member"]["status"]
        assert update["member"] == {**initial, "status": saved}
        assert saved["text"] == "在翻昨天的聊天"
        assert datetime.fromisoformat(saved["set_at"]).tzinfo == UTC
        stats = recv_until(first, "agent.stats")["stats"]
        assert stats["last_run"]["status"] == "pass"

    with (
        TestClient(create_app(config)) as client,
        client.websocket_connect("/ws") as ws,
    ):
        snapshot = recv_until(ws, "snapshot")
        assert snapshot["messages"] == []
        assert snapshot["members"][1] == update["member"]
        ws.send_json(wake)
        cleared = recv_until(ws, "member.updated", "agent.stats")
        assert cleared == {"type": "member.updated", "member": initial}
        reply = recv_until(ws, "message.created", "agent.stats")
        assert reply["type"] == "message.created", reply
        assert reply["message"]["body"] == "翻完啦"
        assert recv_until(ws, "agent.stats")["stats"]["last_run"]["status"] == "ok"

    with (
        TestClient(create_app(config)) as client,
        client.websocket_connect("/ws") as ws,
    ):
        assert recv_until(ws, "snapshot")["members"][1] == initial


def test_resting_member_can_be_woken_over_websocket(tmp_path, monkeypatch):
    monkeypatch.delenv("LOUNGE_TOKEN", raising=False)
    monkeypatch.setattr(WakeEngine, "_now", lambda engine: datetime(2026, 1, 6, 22, 0, tzinfo=UTC))
    data = make_config(tmp_path).model_dump()
    data["members"][1]["schedule"] = {"online": ["23:00-01:00"]}
    script = (
        "import sys\n"
        "assert sys.stdin.read().splitlines()[0] == '我正在休息，被Alex叫醒了。'\n"
        "print('听见铃声了')"
    )
    data["members"][1]["adapter"] = {
        "type": "command",
        "argv": [sys.executable, "-c", script],
    }
    with (
        TestClient(create_app(LoungeConfig.model_validate(data))) as client,
        client.websocket_connect("/ws") as ws,
    ):
        snap = recv_until(ws, "snapshot")
        assert snap["schedule"]["willow"] == {
            "online": False,
            "next_online_at": "2026-01-06T23:00:00+00:00",
        }
        ws.send_json({"type": "agent.wake", "member_id": "willow"})
        event = recv_until(ws, "message.created")
        assert event["message"]["author"] == "willow"
        assert event["message"]["body"] == "听见铃声了"
        assert recv_until(ws, "agent.stats")["stats"]["last_run"]["status"] == "ok"
        ws.send_json({"type": "runs.list", "member_id": "willow"})
        (run,) = recv_until(ws, "runs")["runs"]
        assert run["trigger"] == "human"


def test_typing_broadcast(client):
    with client.websocket_connect("/ws") as a, client.websocket_connect("/ws") as b:
        recv_until(a, "snapshot")
        recv_until(b, "snapshot")
        a.send_json({"type": "typing", "on": True})
        assert recv_until(b, "typing")["members"] == ["alex"]
        a.send_json({"type": "message.send", "body": "done"})
        assert recv_until(b, "typing")["members"] == []


def test_rejections_keep_the_socket_open(client):
    with client.websocket_connect("/ws") as ws:
        recv_until(ws, "snapshot")
        ws.send_json({"type": "message.send", "body": "   ", "client_id": "x"})
        err = recv_until(ws, "error")
        assert err["code"] == "rejected" and err["client_id"] == "x"
        ws.send_json({"type": "message.send", "body": "y" * 51})
        assert "longer than 50" in recv_until(ws, "error")["message"]
        ws.send_json({"type": "message.send", "body": "z", "reply_to": 999})
        assert "does not exist" in recv_until(ws, "error")["message"]
        ws.send_json({"type": "nope"})
        assert recv_until(ws, "error")["code"] == "bad_event"
        ws.send_json(["not", "an", "object"])
        assert recv_until(ws, "error")["code"] == "bad_event"
        ws.send_json({"type": "message.send", "body": "still here"})
        assert recv_until(ws, "message.created")["message"]["body"] == "still here"


def test_history_paging_and_persistence(tmp_path, monkeypatch):
    monkeypatch.delenv("LOUNGE_TOKEN", raising=False)
    cfg = make_config(tmp_path)
    with TestClient(create_app(cfg)) as c, c.websocket_connect("/ws") as ws:
        recv_until(ws, "snapshot")
        for i in range(5):
            ws.send_json({"type": "message.send", "body": f"m{i}"})
            recv_until(ws, "message.created")

    with TestClient(create_app(cfg)) as c, c.websocket_connect("/ws") as ws:
        snap = recv_until(ws, "snapshot")
        assert [m["body"] for m in snap["messages"]] == ["m2", "m3", "m4"]
        assert snap["has_more"] is True
        ws.send_json({"type": "history.before", "before_id": snap["messages"][0]["id"]})
        hist = recv_until(ws, "history")
        assert [m["body"] for m in hist["messages"]] == ["m0", "m1"]
        assert hist["has_more"] is False


def test_foreign_origin_is_rejected(client):
    with (
        pytest.raises(WebSocketDisconnect) as info,
        client.websocket_connect("/ws", headers={"origin": "https://evil.example"}) as ws,
    ):
        ws.receive_json()
    assert info.value.code == 1008
    with client.websocket_connect("/ws", headers={"origin": "http://testserver"}) as ws:
        assert recv_until(ws, "snapshot")["me"] == "alex"


@pytest.mark.parametrize(
    ("origin", "host", "ok"),
    [
        (None, "localhost:8790", True),
        ("http://localhost:8790", "localhost:8790", True),
        ("http://LOCALHOST:8790", "localhost:8790", True),
        ("http://localhost:8791", "localhost:8790", False),
        ("http://localhost:8790.evil.example", "localhost:8790", False),
        ("null", "localhost:8790", False),
        ("http://localhost:8790", None, False),
    ],
)
def test_origin_allowed(origin, host, ok):
    assert origin_allowed(origin, host) is ok


def test_token_required_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("LOUNGE_TOKEN", "s3cret")
    with TestClient(create_app(make_config(tmp_path))) as c:
        with pytest.raises(WebSocketDisconnect), c.websocket_connect("/ws?token=wrong") as ws:
            ws.receive_json()
        with c.websocket_connect("/ws?token=s3cret") as ws:
            assert recv_until(ws, "snapshot")["me"] == "alex"


def test_snapshot_is_always_the_first_frame(client):
    with client.websocket_connect("/ws") as a:
        assert a.receive_json()["type"] == "snapshot"
        a.send_json({"type": "message.send", "body": "before b joins"})
        recv_until(a, "message.created")
        with client.websocket_connect("/ws") as b:
            snap = b.receive_json()
            assert snap["type"] == "snapshot"
            assert [m["body"] for m in snap["messages"]] == ["before b joins"]
            b.send_json({"type": "message.send", "body": "after"})
            ev = recv_until(b, "message.created")
            assert ev["message"]["body"] == "after"


def test_agent_reply_end_to_end(tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    monkeypatch.delenv("LOUNGE_TOKEN", raising=False)
    fake = str(Path(__file__).with_name("fake_agent.py"))
    cfg = make_config(tmp_path)
    data = cfg.model_dump()
    data["limits"]["max_message_chars"] = 20000
    data["members"][1]["adapter"] = {"type": "command", "argv": [sys.executable, "-I", fake]}
    cfg = LoungeConfig.model_validate(data)
    with TestClient(create_app(cfg)) as c, c.websocket_connect("/ws") as ws:
        recv_until(ws, "snapshot")
        ws.send_json({"type": "message.send", "body": "hello agent"})
        seen = []
        while True:
            ev = ws.receive_json()
            seen.append(ev)
            if ev["type"] == "message.created" and ev["message"]["author"] == "willow":
                break
        typing = [e["members"] for e in seen if e["type"] == "typing"]
        assert typing == [["willow"], []]
        assert all(e["type"] != "message.delta" for e in seen)
        assert ev["message"]["body"] == "heard: hello agent"
        stats = recv_until(ws, "agent.stats")
        assert stats["member_id"] == "willow" and stats["stats"]["runs_today"] == 1
        ws.send_json({"type": "runs.list", "member_id": "willow"})
        runs = recv_until(ws, "runs")
        assert runs["member_id"] == "willow"
        assert runs["runs"] == [
            {
                "id": ev["run_id"],
                "trigger": "human",
                "status": "ok",
                "started_at": stats["stats"]["last_run"]["started_at"],
                "finished_at": stats["stats"]["last_run"]["finished_at"],
                "message_id": ev["message"]["id"],
                "cost_usd": None,
                "error": None,
            }
        ]


def test_serves_built_frontend(tmp_path, monkeypatch):
    monkeypatch.delenv("LOUNGE_TOKEN", raising=False)
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<title>Lounge</title>")
    (dist / "assets" / "app.js").write_text("console.log(1)")
    data = make_config(tmp_path).model_dump()
    data["server"]["static_dir"] = str(dist)
    with TestClient(create_app(LoungeConfig.model_validate(data))) as c:
        assert "Lounge" in c.get("/").text
        assert c.get("/assets/app.js").status_code == 200
        assert c.get("/api/health").json() == {"ok": True}
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "snapshot"


def test_snapshot_room_and_live_activity(client):
    hub = client.app.state.hub
    client.portal.call(hub.set_activity, "willow", "thinking")
    client.portal.call(hub.set_typing, "willow", True)
    with client.websocket_connect("/ws") as ws:
        snap = ws.receive_json()
        assert snap["room"] == {
            "name": "Lounge",
            "reactions": ["❤️", "😂", "👍", "🥺", "🌙", "☕"],
            "quiet": False,
        }
        assert snap["activity"] == {"willow": "thinking"}
        assert snap["typing"] == ["willow"]


@pytest.fixture
def quiet_client(tmp_path, monkeypatch):
    monkeypatch.delenv("LOUNGE_TOKEN", raising=False)
    data = make_config(tmp_path).model_dump()
    data["members"] = data["members"][:1]
    data["room"] = {"name": "客厅", "reactions": ["😂", "☕"]}
    with TestClient(create_app(LoungeConfig.model_validate(data))) as c:
        yield c


def test_reaction_toggle_fanout_snapshot_and_history(quiet_client):
    with (
        quiet_client.websocket_connect("/ws") as a,
        quiet_client.websocket_connect("/ws") as b,
    ):
        snap = recv_until(a, "snapshot")
        assert snap["room"] == {"name": "客厅", "reactions": ["😂", "☕"], "quiet": False}
        assert snap["activity"] == {}
        recv_until(b, "snapshot")
        a.send_json({"type": "message.send", "body": "hello"})
        first = recv_until(a, "message.created")["message"]
        assert first["reactions"] == {}
        recv_until(b, "message.created")
        for expected in ({"😂": ["alex"]}, {}, {"😂": ["alex"]}):
            a.send_json({"type": "reaction.toggle", "message_id": first["id"], "emoji": "😂"})
            for ws in (a, b):
                assert recv_until(ws, "reaction.updated") == {
                    "type": "reaction.updated",
                    "message_id": first["id"],
                    "reactions": expected,
                }
        with quiet_client.websocket_connect("/ws") as c:
            snap = recv_until(c, "snapshot")
            assert snap["messages"][0]["reactions"] == {"😂": ["alex"]}
            c.send_json({"type": "history.before", "before_id": first["id"] + 1})
            hist = recv_until(c, "history")
            assert hist["messages"][0]["reactions"] == {"😂": ["alex"]}


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({}, "bad_event"),
        ({"message_id": 1}, "bad_event"),
        ({"message_id": "1", "emoji": "😂"}, "bad_event"),
        ({"message_id": True, "emoji": "😂"}, "bad_event"),
        ({"message_id": 1.0, "emoji": "😂"}, "bad_event"),
        ({"message_id": 1, "emoji": ["😂"]}, "bad_event"),
        ({"message_id": 1, "emoji": None}, "bad_event"),
        ({"message_id": 1, "emoji": "👍"}, "rejected"),
        ({"message_id": 1, "emoji": ""}, "rejected"),
        ({"message_id": 999, "emoji": "😂"}, "rejected"),
        ({"message_id": 2**100, "emoji": "😂"}, "rejected"),
    ],
)
def test_reaction_errors_leave_socket_open(quiet_client, fields, code):
    with quiet_client.websocket_connect("/ws") as ws:
        recv_until(ws, "snapshot")
        ws.send_json({"type": "message.send", "body": "hello"})
        message_id = recv_until(ws, "message.created")["message"]["id"]
        ws.send_json({"type": "reaction.toggle", **fields})
        assert recv_until(ws, "error")["code"] == code
        ws.send_json({"type": "reaction.toggle", "message_id": message_id, "emoji": "😂"})
        assert recv_until(ws, "reaction.updated")["reactions"] == {"😂": ["alex"]}


def test_quiet_state_fans_out_and_survives_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("LOUNGE_TOKEN", raising=False)
    config = make_config(tmp_path)
    with (
        TestClient(create_app(config)) as c,
        c.websocket_connect("/ws") as a,
        c.websocket_connect("/ws") as b,
    ):
        room = recv_until(a, "snapshot")["room"]
        recv_until(b, "snapshot")
        a.send_json({"type": "room.quiet", "quiet": True})
        for ws in (a, b):
            assert recv_until(ws, "room.updated") == {
                "type": "room.updated",
                "room": {**room, "quiet": True},
            }
    with TestClient(create_app(config)) as c, c.websocket_connect("/ws") as ws:
        assert recv_until(ws, "snapshot")["room"] == {**room, "quiet": True}
        ws.send_json({"type": "message.send", "body": "still quiet"})
        assert recv_until(ws, "message.created")["message"]["body"] == "still quiet"
        c.portal.call(c.app.state.engine.idle)
        ws.send_json({"type": "room.quiet", "quiet": False})
        assert recv_until(ws, "room.updated")["room"] == room
        c.portal.call(c.app.state.engine.idle)
        ws.send_json({"type": "runs.list", "member_id": "willow"})
        assert recv_until(ws, "runs")["runs"] == []


def test_agent_wake_and_stop_over_websocket(tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    monkeypatch.delenv("LOUNGE_TOKEN", raising=False)
    fake = str(Path(__file__).with_name("fake_agent.py"))
    data = make_config(tmp_path).model_dump()
    data["limits"]["agent_turns_per_day"] = 0
    data["members"][1]["adapter"] = {
        "type": "command",
        "argv": [sys.executable, "-I", fake, "sleep"],
    }
    config = LoungeConfig.model_validate(data)
    with TestClient(create_app(config)) as c, c.websocket_connect("/ws") as ws:
        recv_until(ws, "snapshot")
        ws.send_json({"type": "room.quiet", "quiet": True})
        recv_until(ws, "room.updated")
        ws.send_json({"type": "agent.wake", "member_id": "willow"})
        assert recv_until(ws, "activity")["members"] == {"willow": "thinking"}
        ws.send_json({"type": "agent.stop", "member_id": "willow"})
        assert recv_until(ws, "message.discarded")["reason"] == "stopped"
        assert recv_until(ws, "activity")["members"] == {}
        assert recv_until(ws, "agent.stats")["stats"]["turns_today"] == 0
        ws.send_json({"type": "runs.list", "member_id": "willow"})
        (run,) = recv_until(ws, "runs")["runs"]
        assert (run["status"], run["trigger"]) == ("stopped", "human")


def test_runs_list_returns_ten_newest_finished_runs(client):
    store = client.app.state.store
    for i in range(1, 12):
        run_id = client.portal.call(store.start_run, "willow", "human", "2026-12-07")
        assert run_id == i
        client.portal.call(store.finish_run, run_id, "pass")
    client.portal.call(store.start_run, "willow", "human", "2026-12-07")

    with client.websocket_connect("/ws") as ws:
        assert recv_until(ws, "snapshot")["agents"]["willow"]["last_run"]["status"] == "pass"
        ws.send_json({"type": "runs.list", "member_id": "willow"})
        event = recv_until(ws, "runs")
        assert event["member_id"] == "willow"
        assert [run["id"] for run in event["runs"]] == list(range(11, 1, -1))


def test_agent_control_errors_leave_socket_open(client):
    with client.websocket_connect("/ws") as ws:
        recv_until(ws, "snapshot")
        for kind in ("agent.stop", "agent.wake", "runs.list"):
            for member, code in [
                (None, "bad_event"),
                (5, "bad_event"),
                ("alex", "rejected"),
                ("unknown", "rejected"),
            ]:
                ws.send_json({"type": kind, "member_id": member})
                assert recv_until(ws, "error")["code"] == code
        for quiet in (None, 1, "true"):
            ws.send_json({"type": "room.quiet", "quiet": quiet})
            assert recv_until(ws, "error")["code"] == "bad_event"
        ws.send_json({"type": "agent.stop", "member_id": "willow"})
        ws.send_json({"type": "runs.list", "member_id": "willow"})
        assert recv_until(ws, "runs")["runs"] == []
