import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from lounge import store as store_module
from lounge.adapters import AdapterError, Delta, Final
from lounge.chat import ChatService
from lounge.config import LoungeConfig, RhythmConfig, RunLogConfig, ScheduleConfig
from lounge.hub import Hub
from lounge.store import Store
from lounge.wake import engine as wake_module
from lounge.wake import schedule_jitter
from lounge.wake.engine import WakeEngine
from lounge.wake.schedule import DailySchedule

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = datetime(2026, 1, 6, 22, 0, tzinfo=UTC)

        def advance(self, **kwargs):
            self.now += timedelta(**kwargs)

    clock = Clock()
    monkeypatch.setattr(WakeEngine, "_now", lambda engine: clock.now.astimezone(engine._tz))
    monkeypatch.setattr(store_module, "utcnow", lambda: clock.now.isoformat())
    return clock


class SessionScript:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def run(self, prompt):
        raise AssertionError("expected session invocation")

    async def run_session(self, prompt, session_id):
        self.calls.append((prompt, session_id))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, Final):
            yield reply
        else:
            async for event in reply:
                yield event


class PassScript:
    def __init__(self, *replies):
        self.prompts = []
        self.replies = iter(replies)

    async def run(self, prompt):
        self.prompts.append(prompt)
        yield Final(next(self.replies, "[[pass]]"))


def config_for(tmp_path, *, turns=20, **agent_config):
    return LoungeConfig.model_validate(
        {
            "server": {"data_dir": tmp_path / "db"},
            "limits": {
                "agent_turns_per_day": turns,
                "wake_delay_seconds": [0, 0],
                "unread_message_limit": 30,
            },
            "members": [
                {"id": "person", "kind": "human", "display_name": "Person"},
                {
                    "id": "reader",
                    "kind": "agent",
                    "display_name": "Reader",
                    "adapter": {"type": "command", "argv": ["true"]},
                    **agent_config,
                },
                {
                    "id": "peer",
                    "kind": "agent",
                    "display_name": "Peer",
                    "adapter": {"type": "command", "argv": ["true"]},
                },
            ],
        }
    )


def room(config, store, adapter):
    hub = Hub()
    chat = ChatService(config, store, hub)
    engine = WakeEngine(config, store, hub, chat, {"reader": adapter})
    chat.listeners.append(engine)
    return chat, engine


@pytest.mark.parametrize("threshold", [None, 0, -1, True, "60"])
def test_idle_requires_positive_integer_threshold(threshold):
    with pytest.raises(ValidationError, match="idle_rotate_minutes"):
        RhythmConfig(session="idle", idle_rotate_minutes=threshold)


@pytest.mark.parametrize("window", ["9:00-10:00", "22:30-24:00", "12:00-12:00", "09:60-12:00"])
def test_schedule_rejects_invalid_windows(window):
    with pytest.raises(ValidationError, match="online windows"):
        ScheduleConfig(online=[window])


def test_schedule_uses_wall_time_including_skipped_dst_boundary():
    schedule = DailySchedule(["02:10-04:00", "22:00-01:00"])
    tz = ZoneInfo("America/New_York")
    assert schedule.online(datetime(2026, 3, 8, 0, 59, tzinfo=tz))
    now = datetime(2026, 3, 8, 1, 0, tzinfo=tz)
    assert not schedule.online(now)
    assert schedule.next_online(now).isoformat() == "2026-03-08T03:00:00-04:00"


@pytest.mark.parametrize(
    ("notes", "error"),
    [
        ('{"lore":"first","lore":"second"}', "duplicate keys"),
        ('{"lore":"' + "灯" * 301 + '"}', "lore.md exceeds its 300 token budget"),
    ],
)
async def test_idle_rotates_after_success_and_only_publishes_valid_memory(
    tmp_path, clock, caplog, notes, error
):
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "persona.md").write_text("我是读者。", encoding="utf-8")
    (memory / "lore.md").write_text("我记得旧故事。\n", encoding="utf-8")
    config = config_for(
        tmp_path,
        adapter={"type": "codex_cli", "session_id": "fixture-original"},
        memory={"dir": memory},
        rhythm={"session": "idle", "idle_rotate_minutes": 60, "consolidate": True},
    )

    async def multiline_reply():
        prefix = '\n  {\n  "lore": "我记得那盏灯 } #1。"\n'
        yield Delta(prefix)
        assert engine.hub.activity() == {"reader": "thinking"}
        yield Delta("}\n")
        assert engine.hub.activity() == {"reader": "thinking"}
        yield Delta("我回来了。")
        assert engine.hub.activity() == {"reader": "typing"}
        yield Final(prefix + "}\n我回来了。", session_id="fixture-next")

    adapter = SessionScript(
        Final("我在。", session_id="fixture-first"),
        Final("[[pass]]", session_id="fixture-first"),
        AdapterError("warm wake failed"),
        Final(f"{notes}\n照常回复。", session_id="fixture-rejected"),
        Final("[[pass]]", session_id="fixture-rejected"),
        multiline_reply(),
        Final("{}", session_id="fixture-next"),
        Final("[[pass]]", session_id="fixture-later"),
    )
    with closing(Store(config.server.data_dir, RunLogConfig(retention_runs=20))) as store:
        chat, engine = room(config, store, adapter)
        first = await chat.post("person", "那盏灯 @Reader")
        await engine.idle()
        assert adapter.calls[0][1] is None
        assert adapter.calls[0][0].startswith("（回到客厅）")
        assert "我是读者" in adapter.calls[0][0]
        assert await store.agent_session("reader") == ("fixture-first", "fixture-original")
        assert await store.get_cursor("reader") == first.id

        clock.advance(minutes=60)
        second = await chat.post("person", "整整 60 分钟 @Reader")
        await engine.idle()
        assert adapter.calls[1][1] == "fixture-first"
        assert "我是读者" not in adapter.calls[1][0]
        assert await store.last_successful_wake("reader") == clock.now
        assert await store.get_cursor("reader") == second.id

        clock.advance(minutes=59)
        await chat.post("person", "失败的热续 @Reader")
        await engine.idle()
        assert adapter.calls[2][1] == "fixture-first"
        assert await store.get_cursor("reader") == second.id
        clock.advance(minutes=2)
        for index in range(35):
            await store.add_message("person", f"攒下来 {index:02}")
        cold = await chat.post("person", "回来看看 @Reader")
        await engine.idle()
        cold_prompt, resumed = adapter.calls[3]
        assert resumed is None and cold_prompt.startswith("（隔了约 1 小时 1 分钟，我回到客厅）")
        assert "我在" in cold_prompt and "第一行交单行 JSON" in cold_prompt
        assert "没细看" in cold_prompt and "攒下来 00" not in cold_prompt
        assert await store.get_cursor("reader") == cold.id
        assert await store.agent_session("reader") == ("fixture-rejected", "fixture-first")
        checkpoint = "idle-memory-through:reader"
        assert await store.get_state(checkpoint) == str(first.id)
        assert (memory / "lore.md").read_text(encoding="utf-8") == "我记得旧故事。\n"
        assert not (memory / ".backups").exists()
        run = (await store.recent_runs("reader", 1))[0]
        assert run["status"] == "ok"
        trace = await store.run_trace(run["id"])
        (memory_step,) = [step for step in trace["steps"] if step["name"] == "memory"]
        assert memory_step["status"] == "error" and error in memory_step["error"]
        assert error in caplog.text

        await chat.post("person", "热续 @Reader")
        await engine.idle()
        assert adapter.calls[4][1] == "fixture-rejected"
        assert "第一行交单行 JSON" not in adapter.calls[4][0]
        assert await store.get_state(checkpoint) == str(first.id)

        clock.advance(minutes=61)
        retry = await chat.post("person", "再回来看看 @Reader")
        await engine.idle()
        retry_prompt, resumed = adapter.calls[5]
        assert resumed is None and "第一行交单行 JSON" in retry_prompt
        assert "我在" in retry_prompt and "照常回复" in retry_prompt
        assert await store.agent_session("reader") == ("fixture-next", "fixture-rejected")
        assert await store.get_state(checkpoint) == str(retry.id)
        assert (memory / "lore.md").read_text(encoding="utf-8") == "我记得那盏灯 } #1。\n"
        backup = memory / ".backups" / clock.now.date().isoformat() / "lore.md"
        assert backup.read_text(encoding="utf-8") == "我记得旧故事。\n"
        sent = [
            message.body for message in await store.messages_after(0) if message.author == "reader"
        ]
        assert sent == ["我在", "照常回复", "我回来了"]

        reader = config.agents[0]
        assert await engine.consolidate(reader, clock.now.date()) == "ok"
        assert adapter.calls[6][1] == "fixture-next"
        assert await engine.consolidate(reader, clock.now.date()) == "no_chat"
        clock.advance(minutes=61)
        await chat.post("person", "又回来了 @Reader")
        await engine.idle()
        assert adapter.calls[7][1] is None
        assert "第一行交单行 JSON" not in adapter.calls[7][0]
        await engine.close()


@pytest.mark.parametrize(
    ("session", "problem", "error"),
    [
        ("idle", "oversized_note", "people.md exceeds its 400 token budget"),
        ("daily", "invalid_utf8", "people.md must be valid UTF-8"),
        ("persistent", "linked_note", "people.md"),
        ("idle", "oversized_persona", "persona_file exceeds its 3000 byte limit"),
    ],
)
async def test_bad_memory_keeps_wake_working(tmp_path, clock, caplog, session, problem, error):
    directory = tmp_path / "memory"
    directory.mkdir()
    fallback = tmp_path / "fallback.md"
    persona = "我是位读者。" + "灯" * 365
    fallback.write_text(persona, encoding="utf-8")
    agent_config = {"memory": {"dir": directory}, "persona_file": fallback}
    if session != "persistent":
        agent_config["adapter"] = {"type": "codex_cli"}
        agent_config["rhythm"] = {"session": session, "consolidate": True}
        if session == "idle":
            agent_config["rhythm"]["idle_rotate_minutes"] = 60
        adapter = SessionScript(
            Final("我在。", session_id="fixture-first"),
            Final("照常回复。", session_id="fixture-next"),
        )
    else:
        adapter = PassScript("我在。", "照常回复。")
    config = config_for(tmp_path, **agent_config)
    (directory / "lore.md").write_text("还能读到的旧故事", encoding="utf-8")

    with closing(Store(config.server.data_dir, RunLogConfig(retention_runs=20))) as store:
        chat, engine = room(config, store, adapter)
        first = await chat.post("person", "打个招呼 @Reader")
        await engine.idle()
        first_prompt = adapter.prompts[0] if session == "persistent" else adapter.calls[0][0]
        assert persona in first_prompt
        assert "还能读到的旧故事" in first_prompt
        note = directory / "people.md"
        if problem == "oversized_note":
            note.write_text("灯" * 401, encoding="utf-8")
        elif problem == "invalid_utf8":
            note.write_bytes(b"\xff")
        elif problem == "linked_note":
            note.symlink_to(fallback)
        else:
            fallback.write_text("灯" * 1001, encoding="utf-8")
        clock.advance(hours=3)
        next_message = await chat.post("person", "又回来看看 @Reader")
        await engine.idle()
        prompt = adapter.prompts[1] if session == "persistent" else adapter.calls[1][0]
        assert "又回来看看" in prompt
        assert "还能读到的旧故事" not in prompt
        assert "第一行交单行 JSON" not in prompt
        assert await store.get_cursor("reader") == next_message.id
        if session != "persistent":
            assert await store.agent_session("reader") == ("fixture-next", "fixture-first")
        if session == "idle":
            assert await store.get_state("idle-memory-through:reader") == str(first.id)
        run = (await store.recent_runs("reader", 1))[0]
        assert run["status"] == "ok" and run["error"] is None
        trace = await store.run_trace(run["id"])
        read, generate, deliver = trace["steps"]
        assert read["name"] == "memory_read" and read["status"] == "error"
        assert error in read["error"] and error in caplog.text
        assert generate["status"] == deliver["status"] == "ok"
        await engine.close()


@pytest.mark.parametrize("notes", ['{"lore":\n', '[{"lore":"私密内容"}]', "私密内容"])
async def test_idle_rejects_output_without_leading_json_object(tmp_path, clock, notes):
    config = config_for(
        tmp_path,
        adapter={"type": "codex_cli", "session_id": "fixture-original"},
        memory={"dir": tmp_path},
        rhythm={"session": "idle", "idle_rotate_minutes": 60, "consolidate": True},
    )

    async def invalid_reply():
        yield Delta(notes + "\n")
        yield Delta("不能发出。")
        assert engine.hub.activity() == {"reader": "thinking"}
        yield Final(notes + "\n不能发出。", session_id="fixture-rejected")

    adapter = SessionScript(Final("我在。", session_id="fixture-first"), invalid_reply())
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, adapter)
        first = await chat.post("person", "打个招呼 @Reader")
        await engine.idle()
        clock.advance(minutes=61)
        await chat.post("person", "回来看看 @Reader")
        await engine.idle()

        assert await store.agent_session("reader") == ("fixture-first", "fixture-original")
        assert await store.get_cursor("reader") == first.id
        assert await store.get_state("idle-memory-through:reader") == str(first.id)
        assert not (tmp_path / "lore.md").exists()
        sent = [m.body for m in await store.messages_after(0) if m.author == "reader"]
        assert sent == ["我在"]
        run = (await store.recent_runs("reader", 1))[0]
        assert run["status"] == "error"
        assert "expected a leading JSON memory object" in run["error"]
        await engine.close()


async def test_rested_mentions_survive_restart_and_quiet_then_wake_once(tmp_path, clock):
    config = config_for(tmp_path, turns=0, schedule={"online": ["23:00-01:00", "14:00-15:00"]})
    adapter = PassScript()
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, adapter)
        assert (await engine.stats_snapshot())["schedule"]["reader"] == {
            "online": False,
            "next_online_at": "2026-01-06T23:00:00+00:00",
        }
        with pytest.raises(AdapterError, match="resting"):
            await engine.wake("reader")
        await chat.post("person", "Kept mention @Reader")
        for index in range(35):
            await chat.post("person", f"Unread {index:02}")
        await engine.set_quiet(True)
        await engine.close()
        assert not adapter.prompts

    clock.advance(hours=2)
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await engine.load_room_state()
        assert (await engine.stats_snapshot())["schedule"]["reader"]["online"]
        await engine.idle()
        assert not adapter.prompts
        await engine.set_quiet(False)
        await engine.idle()
        (prompt,) = adapter.prompts
        assert "Kept mention" in prompt and "Unread 34" in prompt and "Unread 00" not in prompt
        assert "没细看" in prompt
        await engine._release_deferred(clock.now)
        await engine.idle()
        assert len(adapter.prompts) == 1
        assert (await store.recent_runs("reader", 1))[0]["trigger"] == "human"
        await engine.close()


async def test_rested_agent_chatter_obeys_budget_and_closed_round(tmp_path, clock):
    config = config_for(tmp_path, turns=0, schedule={"online": ["23:00-01:00"]})
    adapter = PassScript()
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, adapter)
        await chat.post("person", "For @Peer")
        await chat.post("peer", "For @Reader")
        assert await store.get_state("deferred:reader") == "agent"
        clock.advance(hours=1)
        await engine._release_deferred(clock.now)
        await engine.idle()
        assert not adapter.prompts
        await chat.post("peer", "Goodnight", meta={"end": True})
        assert not await store.get_state("deferred:reader")
        await chat.post("person", "For @Reader")
        await engine.idle()
        assert len(adapter.prompts) == 1
        assert "For @Reader" in adapter.prompts[0]
        await engine.close()


async def test_clock_tick_updates_status_and_releases_resting_wake(tmp_path, clock, monkeypatch):
    config = config_for(tmp_path, schedule={"online": ["23:00-01:00"]})
    adapter = PassScript()
    ticks = asyncio.Queue()

    async def wait_for_next_tick(seconds):
        assert seconds == 60
        release = asyncio.Event()
        ticks.put_nowait(release)
        await release.wait()

    monkeypatch.setattr(wake_module, "sleep", wait_for_next_tick)
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, adapter)
        events = []
        monkeypatch.setattr(engine.hub, "broadcast", events.append)
        await engine.load_room_state()
        try:
            tick = await asyncio.wait_for(ticks.get(), 1)
            await chat.post("person", "Wake when back @Reader")
            clock.advance(hours=1)
            tick.set()
            tick = await asyncio.wait_for(ticks.get(), 1)
            await engine.idle()
            updates = [event["schedule"] for event in events if event["type"] == "schedule.updated"]
            assert updates[-1]["reader"] == {"online": True, "next_online_at": None}
            assert len(adapter.prompts) == 1

            tick.set()
            await asyncio.wait_for(ticks.get(), 1)
            await engine.idle()
            assert len(adapter.prompts) == 1
        finally:
            await engine.close()


@pytest.mark.parametrize(
    "bedtime",
    [
        ["21:30"],
        ["21:30", "24:00"],
        ["21:30", "21:30"],
        ["02:30", "21:30"],
        ["21:30", "08:30"],
    ],
)
def test_bedtime_rejects_invalid_ranges(bedtime):
    with pytest.raises(ValidationError, match="bedtime"):
        ScheduleConfig(online=["08:30-13:30", "14:30-00:30"], bedtime=bedtime)


def test_bedtime_requires_online_windows():
    with pytest.raises(ValidationError, match="bedtime needs online"):
        ScheduleConfig(bedtime=["21:30", "02:30"])


def test_bedtime_cutoff_in_a_repeated_hour_stays_asleep():
    schedule = DailySchedule(["08:30-13:30", "14:30-00:30"], ("21:30", "01:30"))
    tz = ZoneInfo("America/New_York")
    cutoff = datetime(2026, 11, 1, 1, 30, tzinfo=tz)
    repeated = datetime(2026, 11, 1, 1, 15, tzinfo=tz, fold=1)
    assert not schedule.online(repeated)
    assert schedule.asleep_at(repeated).isoformat() == cutoff.isoformat()
    assert schedule.next_online(repeated).isoformat() == "2026-11-01T08:30:00-05:00"


@pytest.mark.parametrize("reply", ["晚安。 [[sleep]]", "[[sleep]]"])
async def test_chosen_bedtime_survives_restart_and_skims_at_wake(tmp_path, clock, reply):
    config = config_for(
        tmp_path,
        schedule={"online": ["14:30-00:30", "08:30-13:30"], "bedtime": ["21:30", "02:30"]},
    )
    adapter = PassScript(reply)
    with closing(Store(config.server.data_dir, RunLogConfig(retention_runs=10))) as store:
        chat, engine = room(config, store, adapter)
        await chat.post("person", "还醒着吗 @Reader")
        await engine.idle()
        assert "现在 22:00，想睡了可以带 [[sleep]]。" in adapter.prompts[0]
        sent = [
            message.body for message in await store.messages_after(0) if message.author == "reader"
        ]
        assert sent == (["晚安"] if reply.startswith("晚安") else [])
        run = (await store.recent_runs("reader", 1))[0]
        trace = await store.run_trace(run["id"])
        delivery = trace["steps"][-1]["events"]
        assert delivery[0]["data"] == {"type": "sleep", "asleep_at": clock.now.isoformat()}
        asleep = (await engine.stats_snapshot())["schedule"]["reader"]
        assert asleep == {
            "online": False,
            "asleep_at": "2026-01-06T22:00:00+00:00",
            "next_online_at": "2026-01-07T08:30:00+00:00",
        }
        assert engine.schedule_view(clock.now)["peer"]["online"]
        await engine.close()

    clock.advance(hours=3)
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, adapter)
        await engine.load_room_state()
        assert engine.schedule_view(clock.now)["reader"] == asleep
        with pytest.raises(AdapterError, match="resting"):
            await engine.wake("reader")
        await chat.post("person", "Kept mention @Reader")
        for index in range(32):
            await chat.post("person", f"Overnight {index:02}")
        await engine.idle()
        assert len(adapter.prompts) == 1

        clock.advance(hours=7, minutes=30)
        await engine._release_deferred(clock.now)
        await engine.idle()
        assert len(adapter.prompts) == 2
        prompt = adapter.prompts[1]
        assert (
            "Kept mention" in prompt and "Overnight 31" in prompt and "Overnight 00" not in prompt
        )
        assert "没细看" in prompt and "[[sleep]]" not in prompt
        assert engine.schedule_view(clock.now)["reader"] == {"online": True, "next_online_at": None}
        await engine.close()


@pytest.mark.parametrize("bedtime", [None, ["21:30", "02:30"]])
async def test_sleep_marker_is_ignored_early_or_without_bedtime(tmp_path, clock, bedtime):
    clock.advance(minutes=-31)
    config = config_for(tmp_path, schedule={"online": ["08:30-00:30"], "bedtime": bedtime})
    adapter = PassScript("[[sleep]]")
    with closing(Store(config.server.data_dir, RunLogConfig(retention_runs=10))) as store:
        chat, engine = room(config, store, adapter)
        await chat.post("person", "你好 @Reader")
        await engine.idle()
        assert "[[sleep]]" not in adapter.prompts[0]
        assert engine.schedule_view(clock.now)["reader"]["online"]
        assert await store.get_state("asleep:reader") is None
        assert not [
            message for message in await store.messages_after(0) if message.author == "reader"
        ]
        run = (await store.recent_runs("reader", 1))[0]
        trace = await store.run_trace(run["id"])
        assert trace["steps"][-1]["events"][0]["data"] == {"type": "sleep", "asleep_at": None}
        await engine.close()


async def test_bedtime_clock_cutoff_needs_no_wake(tmp_path, clock, monkeypatch):
    config = config_for(
        tmp_path,
        schedule={"online": ["08:30-13:30", "14:30-00:30"], "bedtime": ["21:30", "02:30"]},
    )
    ticks = asyncio.Queue()

    async def wait_for_tick(seconds):
        assert seconds == 60
        tick = asyncio.Event()
        ticks.put_nowait(tick)
        await tick.wait()

    monkeypatch.setattr(wake_module, "sleep", wait_for_tick)
    adapter = PassScript()
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        events = []
        monkeypatch.setattr(engine.hub, "broadcast", events.append)
        clock.advance(hours=4, minutes=29)
        await engine.load_room_state()
        try:
            tick = await asyncio.wait_for(ticks.get(), 1)
            assert engine.schedule_view(clock.now)["reader"]["online"]
            clock.advance(minutes=1)
            tick.set()
            await asyncio.wait_for(ticks.get(), 1)
            assert (await engine.stats_snapshot())["schedule"]["reader"] == {
                "online": False,
                "asleep_at": "2026-01-07T02:30:00+00:00",
                "next_online_at": "2026-01-07T08:30:00+00:00",
            }
            assert events[-1]["type"] == "schedule.updated"
            assert events[-1]["schedule"]["reader"]["asleep_at"] == clock.now.isoformat()
            assert not adapter.prompts
        finally:
            await engine.close()

    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        await engine.load_room_state()
        assert engine.schedule_view(clock.now)["reader"]["asleep_at"] == clock.now.isoformat()
        await engine.close()


@pytest.mark.parametrize("jitter", [0, 60])
async def test_run_finishing_after_cutoff_leaves_overnight_messages_unread(
    tmp_path, clock, monkeypatch, jitter
):
    monkeypatch.setattr(schedule_jitter, "randbelow", lambda size: 0)
    config = config_for(
        tmp_path,
        schedule={
            "online": ["08:30-00:30"],
            "bedtime": ["21:30", "02:30"],
            "drowsy_jitter_minutes": jitter,
        },
    )
    started = asyncio.Event()
    deliver = asyncio.Event()

    class LateReply(PassScript):
        async def run(self, prompt):
            self.prompts.append(prompt)
            if len(self.prompts) == 1:
                started.set()
                await deliver.wait()
                yield Final("晚安")
            else:
                yield Final("[[pass]]")

    adapter = LateReply()
    clock.advance(hours=1 if jitter else 4, minutes=29)
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, adapter)
        try:
            last = await chat.post("person", "Before cutoff @Reader")
            await asyncio.wait_for(started.wait(), 1)
            assert not adapter.prompts[0].startswith("刚醒")
            clock.advance(minutes=1)
            await chat.post("person", "After cutoff @Reader")
            deliver.set()
            await engine.idle()

            assert len(adapter.prompts) == 1
            assert await store.get_cursor("reader") == last.id
            assert await store.get_state("deferred:reader") == "human"
            assert (await store.messages_after(0))[-1].body == "晚安"

            clock.advance(hours=9 if jitter else 6)
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert len(adapter.prompts) == 2
            assert "After cutoff" in adapter.prompts[1]
            if jitter:
                assert adapter.prompts[1].startswith("刚醒，夜里攒了 1 条消息。")
        finally:
            deliver.set()
            await engine.close()


@pytest.mark.parametrize(
    ("settings", "field"),
    [
        ({"drowsy_jitter_minutes": 60}, "drowsy_jitter_minutes"),
        ({"wake_jitter_minutes": 20}, "wake_jitter_minutes"),
        ({"wake_jitter_minutes": -1}, "wake_jitter_minutes"),
        ({"wake_jitter_minutes": True}, "wake_jitter_minutes"),
    ],
)
def test_schedule_jitter_requires_matching_windows_and_nonnegative_minutes(settings, field):
    with pytest.raises(ValidationError, match=field):
        ScheduleConfig(**settings)


@pytest.mark.parametrize("take_latest", [False, True])
async def test_drowsy_cutoff_is_clamped_to_the_bedtime_range(tmp_path, monkeypatch, take_latest):
    monkeypatch.setattr(schedule_jitter, "randbelow", lambda size: size - 1 if take_latest else 0)
    schedule = schedule_jitter.JitteredSchedule(
        ["08:30-13:30", "14:30-00:30"], ("23:45", "00:45"), 60, 0, UTC
    )
    cutoff = (
        datetime(2026, 1, 7, 0, 45, tzinfo=UTC)
        if take_latest
        else datetime(2026, 1, 6, 23, 45, tzinfo=UTC)
    )
    with closing(Store(tmp_path)) as store:
        await schedule.prepare(store, "reader", cutoff.date())
        assert schedule.online(cutoff - timedelta(minutes=1))
        assert schedule.drowsy(cutoff - timedelta(minutes=30))
        assert not schedule.drowsy(cutoff - timedelta(minutes=31))
        assert schedule.asleep_at(cutoff) == cutoff
        assert not schedule.can_sleep(cutoff)


async def test_jitter_survives_restart_and_counts_only_the_night_in_the_first_wake(
    tmp_path, clock, monkeypatch
):
    monkeypatch.setattr(schedule_jitter, "randbelow", lambda size: 0 if size == 121 else size - 1)
    config = config_for(
        tmp_path,
        schedule={
            "online": ["14:30-00:30", "08:30-13:30"],
            "bedtime": ["21:30", "02:30"],
            "drowsy_jitter_minutes": 60,
            "wake_jitter_minutes": 20,
        },
    )
    adapter = PassScript()
    with closing(Store(config.server.data_dir)) as store:
        chat, engine = room(config, store, adapter)
        try:
            clock.advance(minutes=59)
            await engine.load_room_state()
            await engine.wake("reader")
            await engine.idle()
            assert "有点困了" not in adapter.prompts[-1]
            clock.advance(minutes=1)
            await engine.wake("reader")
            await engine.idle()
            assert "现在 23:00，想睡了可以带 [[sleep]]。有点困了。" in adapter.prompts[-1]

            clock.advance(minutes=29)
            await store.add_message("person", "Still awake")
            clock.advance(minutes=1)
            await chat.post("person", "# Night mention @Reader")
            for index in range(34):
                await chat.post("person", f"Night {index:02}")
            await store.add_message("reader", "A reply already in flight")
            await engine.idle()
            assert len(adapter.prompts) == 2
            asleep = engine.schedule_view(clock.now)["reader"]
            assert asleep == {
                "online": False,
                "asleep_at": "2026-01-06T23:30:00+00:00",
                "next_online_at": "2026-01-07T08:50:00+00:00",
            }
        finally:
            await engine.close()

    def unexpected_draw(size):
        raise AssertionError(f"repeated draw of size {size}")

    monkeypatch.setattr(schedule_jitter, "randbelow", unexpected_draw)
    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        try:
            await engine.load_room_state()
            assert engine.schedule_view(clock.now)["reader"] == asleep
            monkeypatch.setattr(schedule_jitter, "randbelow", lambda size: size // 2)
            clock.advance(hours=9, minutes=19)
            with pytest.raises(AdapterError, match="resting"):
                await engine.wake("reader")
            clock.advance(minutes=1)
            await store.add_message("person", "Morning already")
            await engine._release_deferred(clock.now)
            await engine.idle()
            assert adapter.prompts[-1].startswith("刚醒，夜里攒了 35 条消息。\n\n")
            assert "中间还有 6 条没细看" in adapter.prompts[-1]
            assert "Morning already" in adapter.prompts[-1]
        finally:
            await engine.close()

    with closing(Store(config.server.data_dir)) as store:
        _, engine = room(config, store, adapter)
        try:
            await engine.load_room_state()
            await engine.wake("reader")
            await engine.idle()
            assert not adapter.prompts[-1].startswith("刚醒")
            clock.advance(hours=4, minutes=40)
            assert engine.schedule_view(clock.now)["reader"] == {
                "online": False,
                "next_online_at": "2026-01-07T14:50:00+00:00",
            }
            clock.advance(hours=1, minutes=20)
            await engine.wake("reader")
            await engine.idle()
            assert not adapter.prompts[-1].startswith("刚醒")
        finally:
            await engine.close()


@pytest.mark.parametrize(
    ("window", "before", "expected"),
    [
        ("02:10-04:00", (2026, 3, 8, 1, 59), "2026-03-08T03:00:00-04:00"),
        ("01:10-03:00", (2026, 11, 1, 1, 29), "2026-11-01T01:30:00-04:00"),
        ("23:45-04:00", (2026, 2, 1, 23, 59), "2026-02-02T00:05:00-05:00"),
    ],
)
async def test_jittered_wake_uses_real_time_across_clock_boundaries(
    tmp_path, monkeypatch, window, before, expected
):
    zone = ZoneInfo("America/New_York")
    now = datetime(*before, tzinfo=zone)
    monkeypatch.setattr(schedule_jitter, "randbelow", lambda size: size - 1)
    schedule = schedule_jitter.JitteredSchedule([window], None, 0, 20, zone)
    with closing(Store(tmp_path)) as store:
        await schedule.prepare(store, "reader", now.date())
        assert not schedule.online(now)
        wake = schedule.next_online(now)
        assert wake.isoformat() == expected
        assert schedule.online(wake)
