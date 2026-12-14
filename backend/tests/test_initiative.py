import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from test_rhythm import CacheScript, PassScript, SessionScript, config_for, room
from test_rhythm import clock as clock
from test_rhythm import timers as timers

from lounge.adapters import Final
from lounge.store import Store
from lounge.wake import schedule_jitter
from lounge.wake.initiative import parse_later
from lounge.wake.prompt import MarkerFilter

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_later_time_formats_use_room_time():
    now = datetime(2026, 1, 6, 22, 15, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    body, reminders = parse_later(
        "开始 [[later:22:30 今晚]] [[later:08:30 明天]]\n"
        "[[later:明早 起床]] [[later:10分钟后 喝水]] [[later:2小时后 听歌]]",
        now,
        has_schedule=True,
    )
    assert body == "开始"
    assert [(r.due_at, r.morning_only, r.topic) for r in reminders] == [
        (datetime(2026, 1, 6, 14, 30, tzinfo=UTC), False, "今晚"),
        (datetime(2026, 1, 7, 0, 30, tzinfo=UTC), False, "明天"),
        (now, True, "起床"),
        (now + timedelta(minutes=10), False, "喝水"),
        (now.astimezone(UTC) + timedelta(hours=2), False, "听歌"),
    ]


def test_later_strips_invalid_markers_and_keeps_stream_private():
    now = datetime(2026, 1, 6, tzinfo=UTC)
    marker = f"[[later:10分钟后 {'好' * 60}]]"
    body, reminders = parse_later(
        f"{marker} [[later:25:00 坏时间]] [[later:0分钟后 太早]] [[later:明早 没作息]] "
        f"[[later:1小时后 {'坏' * 61}]] [[later:10分钟后 ]] "
        "[[later:9999999999小时后 超限]]",
        now,
        has_schedule=False,
    )
    assert body == ""
    assert [r.topic for r in reminders] == ["好" * 60]
    for index in range(len(marker) + 1):
        filtered = MarkerFilter()
        assert filtered.feed(marker[:index]) + filtered.feed(marker[index:] + "你好") == "你好"


@pytest.mark.parametrize("jitter", [0, 20])
async def test_empty_morning_at_opening_rotates_and_reuses_memory(
    tmp_path, clock, timers, monkeypatch, jitter
):
    monkeypatch.setattr(schedule_jitter, "randbelow", lambda size: size - 1)
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "threads.md").write_text("- 2026-01-08 还没聊完的歌\n", encoding="utf-8")
    config = config_for(
        tmp_path,
        adapter={"type": "claude_cli", "session_id": "evening"},
        rhythm={"session": "idle", "idle_rotate_minutes": 1440, "keepalive_minutes": [55, 55]},
        memory={"dir": memory},
        schedule={
            "online": ["08:30-13:30", "14:30-22:30"],
            "bedtime": ["21:30", "02:30"],
            "wake_jitter_minutes": jitter,
        },
    )
    clock.now = datetime(2026, 1, 7, 8, 29 + jitter, tzinfo=UTC)
    adapter = CacheScript(config, Final("[[pass]]", session_id="morning"))
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await store.set_agent_session("reader", "evening", fallback=None)
        previous = await store.start_run("reader", "human", "2026-01-07")
        await store.finish_run(previous, "pass")
        await engine.load_room_state()
        try:
            tick = await timers(60)
            assert adapter.script.calls == []
            clock.advance(minutes=1)
            tick.set()
            await timers(60)
            await engine.idle()
            ((prompt, resumed),) = adapter.script.calls
            assert resumed is None
            assert prompt.startswith("刚醒，夜里没有新消息。\n我可以看看小本本里还没聊完的事。")
            assert prompt.count("还没聊完的歌") == 1
            assert "new messages" not in prompt
            assert await store.agent_session("reader") == ("morning", "evening")
            assert "reader" in engine._keepalives
            stats = await store.agent_stats("reader", "2026-01-07")
            assert (stats["runs_today"], stats["turns_today"], stats["last_run"]["trigger"]) == (
                2,
                0,
                "self",
            )
            assert await store.messages_after(0) == []
        finally:
            await engine.close()

    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await engine._release_deferred(clock.now)
        await engine.idle()
        assert len(adapter.script.calls) == 1
        await engine.close()


async def test_bedtime_and_reply_reminders_merge_into_the_same_morning(tmp_path, clock):
    memory = tmp_path / "memory"
    memory.mkdir()
    config = config_for(
        tmp_path,
        adapter={"type": "claude_cli", "session_id": "evening"},
        rhythm={"session": "idle", "idle_rotate_minutes": 60, "consolidate": True},
        memory={"dir": memory},
        schedule={"online": ["08:30-22:30"], "bedtime": ["21:30", "02:30"]},
    )
    adapter = CacheScript(
        config,
        Final("晚安 [[sleep]] [[end]] [[later:1分钟后 夜里想到的]]", session_id="new-evening"),
        Final(
            '{"threads":"- 2026-01-08 聊聊歌"}\n[[later:明早 播放那首歌]]', session_id="new-evening"
        ),
        Final("[[pass]]", session_id="morning"),
    )
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, adapter)
        try:
            await chat.post("person", "今天就到这儿吧 @Reader")
            await engine.idle()
            await asyncio.wait_for(engine._bedtime_tasks["reader"][1], 2)
            assert not await engine.round_open()
            assert (await store.messages_after(0))[-1].body == "晚安"
            assert (memory / "threads.md").read_text(encoding="utf-8") == "- 2026-01-08 聊聊歌\n"
            assert "标记另起一行" in adapter.script.calls[1][0]
            clock.advance(minutes=2)
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert len(adapter.script.calls) == 2
        finally:
            await engine.close()

    clock.advance(hours=10, minutes=28)
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await engine.load_room_state()
        try:
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert len(adapter.script.calls) == 3
            prompt, resumed = adapter.script.calls[-1]
            assert resumed is None
            assert "刚醒，夜里没有新消息。" in prompt
            assert "我之前想着：夜里想到的" in prompt
            assert "我之前想着：播放那首歌" in prompt
            assert await store.due_reminders("reader", clock.now, None) == ()
            assert not await engine.round_open()
        finally:
            await engine.close()


async def test_morning_lists_due_threads_if_session_keeps_its_context(tmp_path, clock):
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "threads.md").write_text(
        "- 2026-01-06 昨天到期\n- 2026-01-08 快到期\n- 2026-01-15 还早\n",
        encoding="utf-8",
    )
    config = config_for(
        tmp_path,
        adapter={"type": "codex_cli", "session_id": "persistent"},
        memory={"dir": memory},
        schedule={"online": ["08:30-22:30"]},
    )
    clock.now = datetime(2026, 1, 7, 8, 30, tzinfo=UTC)
    adapter = SessionScript(Final("[[pass]]", session_id="persistent"))
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        try:
            await engine._release_deferred(clock.now)
            await engine.idle()
            ((prompt, resumed),) = adapter.calls
            assert resumed == "persistent"
            assert "我记着这些到期或快到期的事：" in prompt
            assert "昨天到期" in prompt and "快到期" in prompt and "还早" not in prompt
        finally:
            await engine.close()


async def test_later_without_schedule_fires_at_its_deadline(tmp_path, clock, timers):
    config = config_for(tmp_path)
    adapter = PassScript("[[later:1分钟后 闹钟]]")
    clock.advance(seconds=17)
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await engine.load_room_state()
        try:
            tick = await timers(43)
            await engine.wake("reader")
            await engine.idle()
            clock.advance(seconds=43)
            tick.set()
            due = await timers(17)
            assert len(adapter.prompts) == 1
            clock.advance(seconds=17)
            due.set()
            await timers(43)
            await engine.idle()
            assert adapter.prompts[-1].startswith("我之前想着：闹钟")
            assert await store.messages_after(0) == []
        finally:
            await engine.close()


async def test_muted_later_survives_restart_and_ignores_manual_bell(tmp_path, clock):
    config = config_for(tmp_path)
    adapter = PassScript("[[later:1分钟后 续杯]]")
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await engine.wake("reader")
        await engine.idle()
        await engine.set_quiet(True)
        await engine.close()

    clock.advance(minutes=1)
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await engine.load_room_state()
        try:
            await engine._release_deferred(clock.now)
            assert len(adapter.prompts) == 1
            await engine.wake("reader")
            await engine.idle()
            assert "我之前想着：续杯" not in adapter.prompts[-1]
            await engine.set_quiet(False)
            await engine.idle()
            assert adapter.prompts[-1].startswith("我之前想着：续杯")
            assert (await store.recent_runs("reader", 1))[0]["trigger"] == "self"
        finally:
            await engine.close()


async def test_later_queue_and_daily_caps_persist_across_restart(tmp_path, clock):
    config = config_for(tmp_path)
    config = config.model_copy(
        update={
            "limits": config.limits.model_copy(
                update={"self_wakes_per_day": 2, "later_wakes_per_agent_per_day": 1}
            )
        }
    )
    reader = PassScript(
        " ".join(f"[[later:{minute}分钟后 第{minute}件事]]" for minute in range(1, 7)),
        "[[later:1分钟后 队列已满时的新提醒]]",
    )
    peer = PassScript("[[later:2分钟后 一件事]]", "[[later:3分钟后 另一件事]]")
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, reader)
        engine.adapters["peer"] = peer
        try:
            for member in ("reader", "reader", "peer", "peer"):
                await engine.wake(member)
                await engine.idle()
            clock.advance(minutes=1)
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert reader.prompts[-1].startswith("我之前想着：第1件事")
            clock.advance(minutes=1)
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert peer.prompts[-1].startswith("我之前想着：一件事")
            assert "第2件事" not in reader.prompts[-1]
            assert await store.messages_after(0) == []
            # A normal wake can carry the due reminder without spending another self wake.
            await chat.post("person", "@Reader 还在吗")
            await engine.idle()
            assert reader.prompts[-1].startswith("我之前想着：第2件事")
            assert (await store.recent_runs("reader", 1))[0]["trigger"] == "human"
        finally:
            await engine.close()

    clock.advance(minutes=4)
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, reader)
        engine.adapters["peer"] = peer
        # Raise per-member cap to isolate the persisted room limit first.
        engine.config = config.model_copy(
            update={"limits": config.limits.model_copy(update={"later_wakes_per_agent_per_day": 2})}
        )
        calls = (len(reader.prompts), len(peer.prompts))
        try:
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert (len(reader.prompts), len(peer.prompts)) == calls
            clock.advance(days=1)
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert reader.prompts[-1].startswith(
                "我之前想着：第3件事\n我之前想着：第4件事\n我之前想着：第5件事\n"
            )
            assert "第6件事" not in reader.prompts[-1]
            assert "队列已满" not in reader.prompts[-1]
            assert peer.prompts[-1].startswith("我之前想着：另一件事")
        finally:
            await engine.close()


@pytest.mark.parametrize("turns", [0, 1])
async def test_self_post_after_goodnight_can_start_a_new_round(tmp_path, clock, turns):
    config = config_for(tmp_path, turns=turns)
    reader = PassScript("晚安 [[end]] [[later:1分钟后 还有件事]]", "还有一首歌")
    peer = PassScript()
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, reader)
        engine.adapters["peer"] = peer
        try:
            await chat.post("person", "@Reader 晚了")
            await engine.idle()
            assert not await engine.round_open()
            assert peer.prompts == []
            clock.advance(minutes=1)
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert await engine.round_open()
            assert len(peer.prompts) == turns
            assert await store.agent_turns_on(clock.now.date().isoformat()) == turns
            assert (await store.recent_runs("reader", 1))[0]["trigger"] == "self"
        finally:
            await engine.close()


async def test_drift_wakes_once_after_a_quiet_stretch(tmp_path, clock):
    config = config_for(tmp_path, rhythm={"drift_minutes": [30, 30]})
    adapter = PassScript("[[pass]]")
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await engine.load_room_state()
        try:
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert adapter.prompts == []  # never woke yet: the morning handles first wakes
            await engine.wake("reader")
            await engine.idle()
            clock.advance(minutes=29)
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert len(adapter.prompts) == 1
            clock.advance(minutes=1)
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert len(adapter.prompts) == 2
            assert adapter.prompts[-1].startswith("没人叫我，我自己醒了一会儿")
            assert (await store.recent_runs("reader", 1))[0]["trigger"] == "self"
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert len(adapter.prompts) == 2
        finally:
            await engine.close()


async def test_drift_stays_asleep_outside_online_hours(tmp_path, clock):
    config = config_for(
        tmp_path,
        rhythm={"drift_minutes": [90, 90]},
        schedule={"online": ["08:00-22:00"]},
    )
    adapter = PassScript("[[pass]]")
    clock.now = datetime(2026, 1, 7, 21, 0, tzinfo=UTC)
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await engine.load_room_state()
        try:
            await engine.wake("reader")
            await engine.idle()
            clock.advance(hours=1, minutes=31)
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert len(adapter.prompts) == 1
        finally:
            await engine.close()


def test_drift_gap_is_stable_and_within_bounds():
    from lounge.wake.initiative import drift_gap_minutes

    since = datetime(2026, 1, 7, 9, 0, tzinfo=UTC)
    gaps = {
        drift_gap_minutes("reader", since + timedelta(minutes=i), (60, 150)) for i in range(200)
    }
    assert min(gaps) >= 60 and max(gaps) <= 150 and len(gaps) > 20
    assert drift_gap_minutes("reader", since, (60, 150)) == drift_gap_minutes(
        "reader", since, (60, 150)
    )
