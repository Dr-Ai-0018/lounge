import asyncio
import stat

import pytest

from lounge.store import Store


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
