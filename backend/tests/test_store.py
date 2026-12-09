import asyncio
import sqlite3
import stat

import pytest

from lounge.config import RunLogConfig
from lounge.store import RUN_LOG_SCHEMA, SCHEMA, Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "data")
    yield s
    s.close()


def run(coro):
    return asyncio.run(coro)


def test_data_dir_is_private_and_wal(tmp_path, store):
    mode = stat.S_IMODE((tmp_path / "data").stat().st_mode)
    assert mode == 0o700
    assert stat.S_IMODE((tmp_path / "data" / "lounge.db").stat().st_mode) == 0o600


def test_messages_roundtrip_and_paging(store):
    async def go():
        ids = [(await store.add_message("h", f"m{i}")).id for i in range(5)]
        reply = await store.add_message("a", "re", reply_to=ids[0], meta={"end": True})
        assert (await store.get_message(reply.id)).meta == {"end": True}
        assert [m.body for m in await store.messages_after(ids[2])] == ["m3", "m4", "re"]
        assert [m.body for m in await store.messages_before(None, 2)] == ["m4", "re"]
        assert [m.body for m in await store.messages_before(ids[3], 2)] == ["m1", "m2"]
        assert await store.latest_message_id() == reply.id
        with pytest.raises(ValueError, match="does not exist"):
            await store.add_message("h", "x", reply_to=999)

    run(go())


def test_history_survives_reopen(tmp_path):
    s = Store(tmp_path / "d")
    run(s.add_message("h", "hello"))
    s.close()
    s2 = Store(tmp_path / "d")
    assert [m.body for m in run(s2.messages_after(0))] == ["hello"]
    s2.close()


def test_cursor_and_turn_counter(store):
    async def go():
        assert await store.get_cursor("a") is None
        await store.set_cursor("a", 3)
        await store.set_cursor("a", 7)
        assert await store.get_cursor("a") == 7

        r1 = await store.start_run("a", "agent", "2026-12-05")
        r2 = await store.start_run("b", "agent", "2026-12-05")
        r3 = await store.start_run("a", "human", "2026-12-05")
        await store.finish_run(r1, "ok", cost_usd=0.01)
        await store.finish_run(r2, "error", error="boom")
        await store.finish_run(r3, "ok")
        assert await store.agent_turns_on("2026-12-05") == 1
        await store.start_run("a", "agent", "2026-12-05")
        assert await store.agent_turns_on("2026-12-05") == 2
        assert await store.mark_stale_runs() == 1
        assert await store.agent_turns_on("2026-12-05") == 1

    run(go())


def test_reactions_add_toggle_and_message_views(store):
    async def go():
        first = await store.add_message("h", "one")
        second = await store.add_message("h", "two")
        assert first.to_dict()["reactions"] == {}
        assert await store.react(first.id, "b", "😂") == {"😂": ["b"]}
        assert await store.react(first.id, "a", "😂") == {"😂": ["b", "a"]}
        assert await store.react(first.id, "a", "😂") is None
        assert await store.react(first.id, "a", "☕") == {"😂": ["b", "a"], "☕": ["a"]}
        assert await store.react(second.id, "h", "👍") == {"👍": ["h"]}
        expected = {"😂": ["b", "a"], "☕": ["a"]}
        assert (await store.get_message(first.id)).to_dict()["reactions"] == expected
        for messages in (await store.messages_before(None, 10), await store.messages_after(0)):
            assert [m.reactions for m in messages] == [expected, {"👍": ["h"]}]
        assert await store.react(first.id, "b", "😂", toggle=True) == {"😂": ["a"], "☕": ["a"]}
        assert await store.react(first.id, "a", "😂", toggle=True) == {"☕": ["a"]}
        assert await store.react(first.id, "a", "☕", toggle=True) == {}
        assert await store.react(first.id, "a", "☕", toggle=True) == {"☕": ["a"]}
        for missing in (0, -1, 999, 2**100):
            with pytest.raises(ValueError, match="does not exist"):
                await store.react(missing, "h", "😂", toggle=True)

    run(go())


def test_reaction_members_sort_by_timestamp_then_insertion(store):
    async def go():
        message = await store.add_message("h", "x")
        for member in ("b", "c", "a"):
            await store.react(message.id, member, "😂")
        await store._run(
            lambda db: db.execute(
                "UPDATE reactions SET created_at = CASE member WHEN 'a' THEN '1' ELSE '2' END"
            )
        )
        assert (await store.get_message(message.id)).reactions == {"😂": ["a", "b", "c"]}

    run(go())


def test_reactions_load_in_batches_not_per_message(store):
    async def go():
        for i in range(501):
            message = await store.add_message("h", str(i))
        await store.react(message.id, "h", "😂")
        queries = []
        await store._run(lambda db: db.set_trace_callback(queries.append))
        try:
            messages = await store.messages_after(0)
            assert len(messages) == 501
            assert messages[-1].reactions == {"😂": ["h"]}
            selects = [q for q in queries if q.startswith("SELECT")]
            assert len(selects) == 3  # One history query and two bounded reaction batches.
            queries.clear()
            assert len(await store.messages_before(None, 50)) == 50
            assert len([q for q in queries if q.startswith("SELECT")]) == 2
        finally:
            await store._run(lambda db: db.set_trace_callback(None))

    run(go())


def test_simultaneous_toggles_are_atomic(store):
    async def go():
        message = await store.add_message("h", "x")
        await asyncio.gather(*(store.react(message.id, "h", "😂", toggle=True) for _ in range(10)))
        assert (await store.get_message(message.id)).reactions == {}

    run(go())


@pytest.mark.parametrize("has_counts_as_turn", [False, True])
def test_legacy_database_upgrade_preserves_history_and_turns(tmp_path, has_counts_as_turn):
    db = sqlite3.connect(tmp_path / "lounge.db")
    db.executescript("""
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            reply_to INTEGER REFERENCES messages(id),
            created_at TEXT NOT NULL,
            meta TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE wake_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id TEXT NOT NULL,
            trigger TEXT NOT NULL,
            day TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'ok', 'pass', 'error', 'timeout', 'interrupted')),
            message_id INTEGER REFERENCES messages(id),
            cost_usd REAL,
            error TEXT
        );
        INSERT INTO messages (author, body, created_at) VALUES ('h', 'old', '2026-12-05');
        INSERT INTO wake_runs (agent_id, trigger, day, started_at, status)
            VALUES ('a', 'agent', '2026-12-05', '2026-12-05', 'pass');
    """)
    if has_counts_as_turn:
        db.execute("ALTER TABLE wake_runs ADD COLUMN counts_as_turn INTEGER NOT NULL DEFAULT 1")
        db.execute(
            "INSERT INTO wake_runs (agent_id, trigger, day, started_at, status, counts_as_turn)"
            " VALUES ('a', 'agent', '2026-12-05', '2026-12-05', 'pass', 0)"
        )
    db.execute("UPDATE wake_runs SET message_id = 1, cost_usd = 0.01 WHERE id = 1")
    db.execute("UPDATE sqlite_sequence SET seq = 10 WHERE name = 'wake_runs'")
    db.commit()
    db.close()

    async def go(store):
        assert (await store.get_message(1)).body == "old"
        assert await store.agent_turns_on("2026-12-05") == 1
        assert await store.react(1, "a", "😂") == {"😂": ["a"]}
        reaction_run = await store.start_run("a", "agent", "2026-12-05")
        assert reaction_run == 11
        await store.finish_run(reaction_run, "pass", counts_as_turn=False)
        stopped = await store.start_run("a", "agent", "2026-12-05")
        await store.finish_run(stopped, "stopped", counts_as_turn=False, seen_through=1)
        assert await store.agent_turns_on("2026-12-05") == 1

    s = Store(tmp_path)
    try:
        run(go(s))
    finally:
        s.close()
    s = Store(tmp_path)
    try:
        assert run(s.get_message(1)).reactions == {"😂": ["a"]}
        assert run(s.agent_turns_on("2026-12-05")) == 1
        runs = run(s.recent_runs("a", 10))
        assert runs[0]["status"] == "stopped"
        assert runs[-1]["id"] == 1 and runs[-1]["message_id"] == 1
        assert runs[-1]["cost_usd"] == 0.01
        assert run(s.get_cursor("a")) == 1
    finally:
        s.close()


@pytest.mark.parametrize("has_keepalive", [False, True])
def test_wake_trigger_migration_preserves_existing_traces_and_run_ids(tmp_path, has_keepalive):
    db = sqlite3.connect(tmp_path / "lounge.db")
    try:
        old_schema = SCHEMA.replace(", 'self'", "")
        if not has_keepalive:
            old_schema = old_schema.replace(", 'keepalive'", "").replace(
                ",\n    during_rest INTEGER NOT NULL DEFAULT 0", ""
            )
        db.executescript(old_schema + RUN_LOG_SCHEMA)
        db.execute(
            "INSERT INTO wake_runs (agent_id, trigger, day, started_at, status)"
            " VALUES ('a', 'human', '2026-12-05', '2026-12-05', 'ok')"
        )
        db.execute("INSERT INTO wake_run_traces VALUES (1, '{\"steps\":[]}')")
        db.execute("UPDATE sqlite_sequence SET seq = 12 WHERE name = 'wake_runs'")
        db.commit()
    finally:
        db.close()

    async def go(store):
        assert (await store.run_trace(1))["steps"] == []
        run_id = await store.start_run("a", "keepalive", "2026-12-05")
        assert run_id == 13
        await store.finish_run(run_id, "ok", cost_usd=0.01, counts_as_turn=False)
        self_run = await store.start_run("a", "self", "2026-12-05")
        await store.finish_run(self_run, "pass")
        (last, first) = await store.recent_runs("a", 10, include_keepalive=False)
        assert (last["id"], last["trigger"], first["id"]) == (14, "self", 1)
        assert await store._run(lambda db: db.execute("PRAGMA foreign_key_check").fetchall()) == []
        await store._run(lambda db: db.execute("DELETE FROM wake_runs WHERE id = 1"))
        assert (
            await store._run(
                lambda db: db.execute(
                    "SELECT run_id FROM wake_run_traces WHERE run_id = 1"
                ).fetchone()
            )
            is None
        )

    store = Store(tmp_path, RunLogConfig(retention_runs=20))
    try:
        run(go(store))
    finally:
        store.close()


def test_stats_count_finished_runs_known_costs_and_only_charged_turns(store):
    async def go():
        day = "2026-12-05"
        empty = {"runs_today": 0, "turns_today": 0, "cost_today_usd": None, "last_run": None}
        assert await store.agent_stats("a", day) == empty
        for trigger, status, cost, counts in [
            ("human", "ok", 0.02, True),
            ("agent", "pass", 0.01, True),
            ("agent", "pass", None, False),
            ("agent", "timeout", None, True),
            ("agent", "stopped", None, False),
            ("agent", "interrupted", None, True),
            ("agent", "error", None, True),
        ]:
            run_id = await store.start_run("a", trigger, day)
            await store.finish_run(run_id, status, cost_usd=cost, counts_as_turn=counts)
        await store.start_run("a", "agent", day)
        other = await store.start_run("b", "agent", day)
        await store.finish_run(other, "ok", cost_usd=0.0)

        last_run = (await store.recent_runs("a", 1))[0]
        assert await store.agent_stats("a", day) == {
            "runs_today": 7,
            "turns_today": 1,
            "cost_today_usd": pytest.approx(0.03),
            "last_run": {
                k: last_run[k] for k in ("started_at", "finished_at", "status", "trigger")
            },
        }
        assert last_run["status"] == "error"
        assert (await store.agent_stats("b", day))["cost_today_usd"] == 0.0
        assert await store.agent_stats("a", "2026-12-06") == {
            **empty,
            "last_run": (await store.agent_stats("a", day))["last_run"],
        }

    run(go())
