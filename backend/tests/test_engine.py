import asyncio

import pytest

from lounge.adapters import AdapterError, Delta, Final
from lounge.chat import ChatService
from lounge.config import LoungeConfig
from lounge.hub import Hub
from lounge.store import Store
from lounge.wake.engine import WakeEngine

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Recorder:
    """Collects broadcast events like a connected client would."""

    def __init__(self, hub):
        self.events = []
        hub.broadcast = self.events.append  # type: ignore[method-assign]

    def of(self, kind):
        return [e for e in self.events if e["type"] == kind]


class Scripted:
    """A fake agent: replies come from a function of the prompt; optional gate to hold it."""

    def __init__(self, reply, gate=None, chunks=1):
        self.reply = reply
        self.gate = gate
        self.chunks = chunks
        self.prompts = []

    async def run(self, prompt):
        self.prompts.append(prompt)
        if self.gate is not None:
            await self.gate.wait()
        text = self.reply(prompt, len(self.prompts))
        if isinstance(text, Exception):
            raise text
        step = max(1, len(text) // self.chunks)
        for i in range(0, len(text), step):
            yield Delta(text[i : i + step])
        yield Final(text, cost_usd=0.01)


def make(tmp_path, adapters, turns=20, extra_agents=()):
    members = [{"id": "alex", "display_name": "Alex", "kind": "human"}]
    for aid in ["willow", "rowan", *extra_agents]:
        members.append(
            {
                "id": aid,
                "display_name": aid.title(),
                "kind": "agent",
                "adapter": {"type": "command", "argv": ["true"], "timeout_seconds": 5},
            }
        )
    config = LoungeConfig.model_validate(
        {
            "server": {"data_dir": str(tmp_path / "d")},
            "limits": {"agent_turns_per_day": turns},
            "members": members,
        }
    )
    store = Store(config.server.data_dir)
    hub = Hub()
    rec = Recorder(hub)
    chat = ChatService(config, store, hub)
    engine = WakeEngine(config, store, hub, chat, adapters=adapters)
    chat.listeners.append(engine)
    return config, store, chat, engine, rec


async def bodies(store):
    return [(m.author, m.body) for m in await store.messages_after(0)]


def always(text):
    return lambda prompt, n: text


async def test_human_message_wakes_all_agents_and_they_chat_until_the_cap(tmp_path):
    adapters = {"willow": Scripted(lambda p, n: f"w{n}"), "rowan": Scripted(lambda p, n: f"r{n}")}
    config, store, chat, engine, rec = make(tmp_path, adapters, turns=4)
    await chat.post("alex", "hello all")
    await engine.idle()
    msgs = await bodies(store)
    agent_msgs = [m for m in msgs if m[0] != "alex"]
    # 2 human-triggered replies + 4 agent-triggered replies, then the brake holds.
    assert len(agent_msgs) == 6
    assert await store.agent_turns_on(engine._today()) == 4
    store.close()


async def test_nobody_wakes_themselves_and_mentions_narrow_targets(tmp_path):
    adapters = {"willow": Scripted(always("[[pass]]")), "rowan": Scripted(always("[[pass]]"))}
    config, store, chat, engine, rec = make(tmp_path, adapters)
    await chat.post("alex", "just you @willow")
    await engine.idle()
    assert len(adapters["willow"].prompts) == 1
    assert adapters["rowan"].prompts == []
    assert len(rec.of("message.discarded")) == 1
    assert await bodies(store) == [("alex", "just you @willow")]
    store.close()


async def test_messages_arriving_mid_run_are_batched_into_the_next_run(tmp_path):
    gate = asyncio.Event()
    willow = Scripted(always("zq-own-reply [[end]]"), gate=gate)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await chat.post("alex", "one @willow")
    await asyncio.sleep(0.05)
    await chat.post("alex", "two @willow")
    await chat.post("alex", "three @willow")
    gate.set()
    await engine.idle()
    assert len(willow.prompts) == 2
    assert "one" in willow.prompts[0] and "two" not in willow.prompts[0]
    assert "two" in willow.prompts[1] and "three" in willow.prompts[1]
    assert "zq-own-reply" not in willow.prompts[1], "an agent is not shown its own messages"
    store.close()


async def test_end_marker_stops_in_flight_replies_from_waking_anyone(tmp_path):
    rowan_gate = asyncio.Event()
    willow = Scripted(always("goodnight [[end]]"))
    rowan = Scripted(lambda p, n: "still talking", gate=rowan_gate)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow, "rowan": rowan})
    await chat.post("alex", "night everyone")
    await asyncio.sleep(0.05)  # willow ends the round while rowan is still running
    assert not await engine.round_open()
    rowan_gate.set()
    await engine.idle()
    assert len(willow.prompts) == 1, "rowan's late reply must not wake willow again"
    assert len(rowan.prompts) == 1
    msgs = await bodies(store)
    assert ("willow", "goodnight") in msgs and ("rowan", "still talking") in msgs
    ended = [m for m in await store.messages_after(0) if m.meta.get("end")]
    assert [m.author for m in ended] == ["willow"]

    # A human speaking reopens the round.
    willow.reply = always("[[pass]]")
    rowan.reply = always("[[pass]]")
    await chat.post("alex", "morning!")
    await engine.idle()
    assert await engine.round_open()
    assert len(willow.prompts) == 2 and len(rowan.prompts) == 2
    store.close()


async def test_human_messages_ignore_the_daily_cap(tmp_path):
    willow = Scripted(always("hi"))
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow}, turns=0)
    for i in range(3):
        await chat.post("alex", f"ping {i} @willow")
        await engine.idle()
    assert len(willow.prompts) == 3
    store.close()


async def test_failures_are_recorded_not_retried_and_messages_carry_over(tmp_path):
    willow = Scripted(lambda p, n: AdapterError("boom") if n == 1 else "recovered")
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await chat.post("alex", "first @willow")
    await engine.idle()
    assert len(willow.prompts) == 1
    assert rec.of("message.discarded")
    assert await store.get_cursor("willow") is None

    await chat.post("alex", "second @willow")
    await engine.idle()
    assert len(willow.prompts) == 2
    assert "first" in willow.prompts[1] and "second" in willow.prompts[1]
    assert (await bodies(store))[-1] == ("willow", "recovered")
    store.close()


async def test_timeout_kills_the_run(tmp_path):
    never = asyncio.Event()
    willow = Scripted(always("late"), gate=never)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    adapter_cfg = config.member("willow").adapter
    object.__setattr__(adapter_cfg, "timeout_seconds", 0.1)
    await chat.post("alex", "hurry @willow")
    await engine.idle()
    assert rec.of("message.discarded")
    assert await bodies(store) == [("alex", "hurry @willow")]
    store.close()


async def test_streaming_deltas_typing_and_run_id(tmp_path):
    willow = Scripted(always("hello there friend"), chunks=3)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await chat.post("alex", "hi @willow")
    await engine.idle()
    deltas = rec.of("message.delta")
    assert len(deltas) >= 3
    assert "".join(d["text"] for d in deltas) == "hello there friend"
    created = [e for e in rec.of("message.created") if e["message"]["author"] == "willow"]
    assert created[0]["run_id"] == deltas[0]["run_id"]
    typing = [e["members"] for e in rec.of("typing")]
    assert typing == [["willow"], []]
    store.close()


async def test_concurrent_agents_cannot_overshoot_the_cap(tmp_path):
    adapters = {a: Scripted(always(f"from {a}")) for a in ["willow", "rowan", "ash", "elm"]}
    config, store, chat, engine, rec = make(
        tmp_path, adapters, turns=3, extra_agents=("ash", "elm")
    )
    await chat.post("alex", "go")
    await engine.idle()
    assert await store.agent_turns_on(engine._today()) == 3
    store.close()


class CumulativeCost(Scripted):
    def __init__(self, totals):
        super().__init__(always("hi"))
        self.totals = iter(totals)

    async def run(self, prompt):
        self.prompts.append(prompt)
        yield Final("hi", cost_usd=next(self.totals), cost_is_cumulative=True)


async def test_cumulative_cost_becomes_per_run_delta(tmp_path):
    willow = CumulativeCost([20.0, 20.4, 20.45])
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    for i in range(3):
        await chat.post("alex", f"q{i} @willow")
        await engine.idle()

    def costs(db):
        return [r[0] for r in db.execute("SELECT cost_usd FROM wake_runs ORDER BY id")]

    assert await store._run(costs) == [None, pytest.approx(0.4), pytest.approx(0.05)]
    store.close()


@pytest.mark.parametrize(
    ("chunks", "shown"),
    [
        (["[[pass]]"], ""),
        (["[[", "pa", "ss]]"], ""),
        (["  \n", "[[pass]]", "\n"], "  \n\n"),
        (["good", "night [[e", "nd]]"], "goodnight "),
        (["a [b] c"], "a [b] c"),
        (["x [[", "y"], "x [[y"),
        (["ends with ["], "ends with "),
    ],
)
def test_marker_filter(chunks, shown):
    from lounge.wake.prompt import MarkerFilter

    f = MarkerFilter()
    assert "".join(f.feed(c) for c in chunks) == shown


async def test_silent_reply_never_streams(tmp_path):
    willow = Scripted(always("[[pass]]"), chunks=4)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await chat.post("alex", "hi @willow")
    await engine.idle()
    assert rec.of("message.delta") == []
    assert len(rec.of("message.discarded")) == 1
    store.close()
