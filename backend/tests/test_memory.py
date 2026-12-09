import asyncio
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pytest

from lounge import store as store_module
from lounge.adapters import AdapterError, Final
from lounge.chat import ChatService
from lounge.cli import main
from lounge.config import LoungeConfig, MemoryConfig
from lounge.hub import Hub
from lounge.store import Store
from lounge.wake.engine import WakeEngine
from lounge.wake.memory import MemoryError_, parse_update, publish_memory, read_memory


def test_memory_budget_and_backups(tmp_path):
    config = MemoryConfig(dir=tmp_path, budget_tokens=22)
    people = tmp_path / "people.md"
    people.write_text("我记得 #1\n", encoding="utf-8")
    before = read_memory(config)
    day = date(2026, 1, 16)
    with pytest.raises(MemoryError_, match="300 token"):
        publish_memory(config, day, before, {"lore": "灯" * 301})
    with pytest.raises(MemoryError_, match="package"):
        publish_memory(config, day, before, {"lore": "灯" * 15})
    assert not (tmp_path / ".backups").exists()
    assert read_memory(config) == before
    for day_dir in ("2026-01-02", "2026-01-03"):
        (tmp_path / ".backups" / day_dir).mkdir(parents=True)

    publish_memory(config, day, before, {"people": "我还记得 #2\n"})
    assert people.read_text(encoding="utf-8") == "我还记得 #2\n"
    assert sorted(path.name for path in (tmp_path / ".backups").iterdir()) == [
        "2026-01-03",
        "2026-01-16",
    ]
    backup = tmp_path / ".backups" / day.isoformat() / "people.md"
    assert backup.read_text(encoding="utf-8") == before["people"]
    with pytest.raises(MemoryError_, match="changed"):
        publish_memory(config, day, before, {"people": ""})
    publish_memory(config, day, read_memory(config), {"people": ""})
    assert people.read_text(encoding="utf-8") == ""
    assert backup.read_text(encoding="utf-8") == before["people"]


@pytest.mark.parametrize(
    "text",
    ['{"persona":"x"}', '{"lore":"x","lore":"y"}', '{"people":[1]}', '{"../outside":"x"}', "[]"],
)
def test_memory_update_rejects_invalid_sections(text):
    with pytest.raises(MemoryError_):
        parse_update(text)


def test_memory_files_do_not_follow_symlinks(tmp_path):
    directory = tmp_path / "memory"
    directory.mkdir()
    private = tmp_path / "private"
    private.write_text("elsewhere", encoding="utf-8")
    (directory / "people.md").symlink_to(private)
    with pytest.raises(OSError):
        read_memory(MemoryConfig(dir=directory))
    assert private.read_text(encoding="utf-8") == "elsewhere"


def test_failed_publication_restores_files_already_replaced(tmp_path, monkeypatch):
    config = MemoryConfig(dir=tmp_path)
    original = {"people": "我记得 #1\n"}
    (tmp_path / "people.md").write_text(original["people"], encoding="utf-8")
    replace = Path.replace

    def fail_lore(source, target):
        if source.name == "lore":
            raise OSError("simulated write failure")
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", fail_lore)
    day = date(2026, 1, 16)
    with pytest.raises(OSError, match="simulated"):
        publish_memory(
            config,
            day,
            original,
            {"people": "我改了 #2\n", "lore": "我记得小灯 #3\n"},
        )
    assert read_memory(config) == original
    assert (tmp_path / ".backups" / day.isoformat() / "people.md").exists()


def test_mixed_script_estimate_and_persona_excluded_from_editable_budget(tmp_path):
    config = MemoryConfig(dir=tmp_path, budget_tokens=404)
    persona = "灯" * 1000
    (tmp_path / "persona.md").write_text(persona, encoding="utf-8")
    original = read_memory(config)
    day = date(2026, 1, 16)
    note = "友𠀀かな한。" + "灯" * 392 + "abc猫"
    publish_memory(config, day, original, {"people": note})
    assert read_memory(config) == {"persona": persona, "people": note}
    with pytest.raises(MemoryError_, match="400 token"):
        publish_memory(config, day, read_memory(config), {"people": note + "d"})


@pytest.mark.parametrize("source", ["persona.md", "persona_file"])
def test_check_reports_persona_byte_limit(tmp_path, capsys, source):
    config = tmp_path / "lounge.toml"
    config.write_text(
        """
[[members]]
id = "person"
display_name = "Person"
kind = "human"

[[members]]
id = "reader"
display_name = "Reader"
kind = "agent"
"""
        + ('persona_file = "fallback.md"\n' if source == "persona_file" else "")
        + """
[members.adapter]
type = "command"
argv = ["true"]

[members.memory]
dir = "."
""",
        encoding="utf-8",
    )
    persona = tmp_path / ("fallback.md" if source == "persona_file" else source)
    args = ["--config", str(config), "check"]
    persona.write_text("灯" * 1000, encoding="utf-8")
    assert main(args) == 0
    persona.write_text("灯" * 1000 + "x", encoding="utf-8")
    assert main(args) == 2
    assert f"member reader: {source} exceeds its 3000 byte limit" in capsys.readouterr().err
    persona.unlink()
    persona.mkdir()
    assert main(args) == 2
    assert f"member reader: {source} must be a regular file" in capsys.readouterr().err


def test_daily_wake_and_bedtime_across_midnight(tmp_path, monkeypatch):
    directory = tmp_path / "memory"
    directory.mkdir()
    (directory / "persona.md").write_text("我是柳。", encoding="utf-8")
    (directory / "lore.md").write_text("我记得旧故事 #1\n", encoding="utf-8")
    config = LoungeConfig.model_validate(
        {
            "limits": {
                "timezone": "Asia/Shanghai",
                "wake_delay_seconds": [0, 0],
                "unread_message_limit": 30,
            },
            "members": [
                {"id": "alex", "kind": "human", "display_name": "Alex"},
                {
                    "id": "willow",
                    "kind": "agent",
                    "display_name": "Willow",
                    "adapter": {"type": "codex_cli", "session_id": "initial"},
                    "memory": {"dir": directory},
                    "rhythm": {"session": "daily", "consolidate": True},
                },
            ],
        }
    )

    async def exercise(store):
        day = date(2026, 1, 6)
        timestamp = "2026-01-06T15:58:00.000+00:00"
        calls = []
        bedtime_started = asyncio.Event()
        bedtime_release = asyncio.Event()
        fail = True

        class Stateful:
            def run(self, prompt):
                raise AssertionError("expected session invocation")

            async def run_session(self, prompt, session_id):
                nonlocal fail
                calls.append((prompt, session_id))
                if prompt.startswith("今天要睡了"):
                    bedtime_started.set()
                    await bedtime_release.wait()
                    yield Final('{"lore":"我记得同一盏灯 #1"}', session_id=session_id)
                elif fail:
                    fail = False
                    raise AdapterError("first attempt failed")
                else:
                    yield Final("我听到了", session_id=session_id or f"fixture-{day}")

        hub = Hub()
        engine = WakeEngine(
            config, store, hub, ChatService(config, store, hub), {"willow": Stateful()}
        )
        monkeypatch.setattr(
            engine, "_now", lambda: datetime.fromisoformat(timestamp).astimezone(engine._tz)
        )
        monkeypatch.setattr(store_module, "utcnow", lambda: timestamp)
        (agent,) = config.agents
        await store.set_agent_session(agent.id, "initial", fallback=None)
        assert await engine.consolidate(agent, day) == "no_chat"

        await store.add_message("alex", "白天好")
        await engine.wake(agent.id)
        await engine.idle()
        assert await store.agent_session(agent.id) == ("initial", None)
        await engine.wake(agent.id)
        await engine.idle()
        assert await store.agent_session(agent.id) == ("fixture-2026-01-06", "initial")
        assert calls[1][0].startswith("（新的一天）")
        assert "我是柳" in calls[1][0]
        own = (await store.messages_before(None, 1))[0]
        assert "run_id" not in own.meta and "thought_ms" not in own.meta
        await store.react(own.id, "alex", "❤️")
        quoted = await store.add_message("alex", "白天再接一句", reply_to=own.id)
        await engine.wake(agent.id)
        await engine.idle()
        assert calls[2][1] == "fixture-2026-01-06"
        assert "白天再接一句" in calls[2][0]
        assert "我是柳" not in calls[2][0] and "旧故事" not in calls[2][0]
        assert await store.get_cursor(agent.id) == quoted.id

        bedtime_day = day
        bedtime = asyncio.create_task(engine.consolidate(agent, bedtime_day))
        await asyncio.wait_for(bedtime_started.wait(), 2)
        try:
            assert calls[3][1] == "fixture-2026-01-06"
            assert "我说了 2 条，被回了 1 条" in calls[3][0]
            assert "❤️ × 1" in calls[3][0]
            assert "拿不准" in calls[3][0] and "#id 或日期" in calls[3][0]
            assert "我是柳" not in calls[3][0] and "旧故事" in calls[3][0]
            assert await store.get_cursor(agent.id) == quoted.id
            day = date(2026, 1, 7)
            timestamp = "2026-01-06T16:01:00.000+00:00"
            await store.add_message("alex", "夜里 @Willow", meta={"mentions": [agent.id]})
            for index in range(35):
                await store.add_message("alex", f"夜聊 {index:02}")
            await engine.wake(agent.id)
            assert len(calls) == 4
        finally:
            bedtime_release.set()
        assert await bedtime == "ok"
        await engine.idle()
        first, resumed = calls[4]
        assert resumed is None
        assert first.startswith("（新的一天）")
        assert first.index("同一盏灯") < first.index("昨天聊到这里") < first.index("夜里 @Willow")
        assert first.count("白天再接一句") == 1
        assert "夜聊 00" not in first and "夜聊 34" in first
        assert "中间还有 5 条没细看" in first
        assert await store.agent_session(agent.id) == ("fixture-2026-01-07", "fixture-2026-01-06")
        assert await engine.consolidate(agent, bedtime_day) == "already_done"
        assert len(await store.recent_runs(agent.id, 10)) == 4
        assert (
            len(
                [message for message in await store.messages_after(0) if message.author == agent.id]
            )
            == 3
        )
        assert (directory / "lore.md").read_text(encoding="utf-8") == "我记得同一盏灯 #1\n"
        assert (directory / ".backups" / "2026-01-06" / "lore.md").exists()
        await engine.close()

    with closing(Store(tmp_path / "db")) as store:
        asyncio.run(asyncio.wait_for(exercise(store), 8))
