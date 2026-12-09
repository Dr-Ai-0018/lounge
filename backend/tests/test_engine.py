import asyncio

import pytest

from lounge.adapters import AdapterError, CliEvent, Delta, Final
from lounge.chat import ChatService
from lounge.config import CodexCliAdapter, LoungeConfig
from lounge.hub import Hub
from lounge.store import Store
from lounge.wake import engine as wake_module
from lounge.wake.bubbles import split_bubbles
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
        self.started = asyncio.Event()

    async def run(self, prompt):
        self.prompts.append(prompt)
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        text = self.reply(prompt, len(self.prompts))
        if isinstance(text, Exception):
            raise text
        step = max(1, len(text) // self.chunks)
        for i in range(0, len(text), step):
            yield Delta(text[i : i + step])
        yield Final(text, cost_usd=0.01)


def make(tmp_path, adapters, turns=20, extra_agents=(), wake_delay=(0, 0), **limit_overrides):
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
    limits = {"agent_turns_per_day": turns, **limit_overrides}
    if wake_delay is not None:
        limits["wake_delay_seconds"] = wake_delay
    config = LoungeConfig.model_validate(
        {
            "server": {"data_dir": str(tmp_path / "d")},
            "limits": limits,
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


@pytest.fixture
def wake_sleeps(monkeypatch):
    sleeps = asyncio.Queue()

    async def sleep(seconds):
        release = asyncio.Event()
        sleeps.put_nowait((seconds, release))
        await release.wait()

    monkeypatch.setattr(wake_module, "sleep", sleep)
    return sleeps


@pytest.mark.parametrize("author", ["alex", "rowan"])
async def test_default_wake_delay_batches_messages_without_showing_activity(
    tmp_path, monkeypatch, wake_sleeps, author
):
    def choose_delay(minimum, maximum):
        assert (minimum, maximum) == (2, 20)
        return 8.5

    monkeypatch.setattr(wake_module, "uniform", choose_delay)
    willow = Scripted(always("[[pass]]"))
    _, store, chat, engine, rec = make(tmp_path, {"willow": willow}, wake_delay=None)

    await chat.post(author, "first message @willow")
    delay, release = await asyncio.wait_for(wake_sleeps.get(), 1)
    assert delay == 8.5
    assert willow.prompts == []
    assert rec.of("activity") == rec.of("typing") == []
    assert (await engine.stats_snapshot())["agents"]["willow"]["runs_today"] == 0

    await chat.post("alex", "second message @willow")
    release.set()
    await asyncio.wait_for(engine.idle(), 1)
    (prompt,) = willow.prompts
    assert "first message" in prompt and "second message" in prompt
    assert wake_sleeps.empty()
    assert (await store.recent_runs("willow", 10))[0]["trigger"] == "human"
    store.close()


async def test_later_automatic_wake_sees_the_earlier_reply(tmp_path, monkeypatch, wake_sleeps):
    draws = iter([3, 18])
    monkeypatch.setattr(wake_module, "uniform", lambda minimum, maximum: next(draws, 0))
    willow = Scripted(always("Already answered @rowan"))
    rowan = Scripted(always("[[pass]]"))
    _, store, chat, engine, _ = make(tmp_path, {"willow": willow, "rowan": rowan}, wake_delay=None)

    await chat.post("alex", "anyone here?")
    early_delay, early = await asyncio.wait_for(wake_sleeps.get(), 1)
    late_delay, late = await asyncio.wait_for(wake_sleeps.get(), 1)
    assert (early_delay, late_delay) == (3, 18)
    early.set()
    await asyncio.wait_for(engine._tasks["willow"], 1)
    assert rowan.prompts == []

    late.set()
    await asyncio.wait_for(engine.idle(), 1)
    (prompt,) = rowan.prompts
    assert "anyone here?" in prompt and "Already answered @rowan" in prompt
    store.close()


async def test_goodnight_does_not_cancel_a_waiting_reply_to_a_human(
    tmp_path, monkeypatch, wake_sleeps
):
    draws = iter([3, 18])
    monkeypatch.setattr(wake_module, "uniform", lambda minimum, maximum: next(draws, 0))
    willow = Scripted(always("night [[end]]"))
    rowan = Scripted(always("night too"))
    _, store, chat, engine, _ = make(tmp_path, {"willow": willow, "rowan": rowan}, wake_delay=None)

    await chat.post("alex", "go to bed you two")
    _, early = await asyncio.wait_for(wake_sleeps.get(), 1)
    _, late = await asyncio.wait_for(wake_sleeps.get(), 1)
    early.set()
    await asyncio.wait_for(engine._tasks["willow"], 1)
    assert not await engine.round_open()

    late.set()
    await asyncio.wait_for(engine.idle(), 1)
    (prompt,) = rowan.prompts
    assert "go to bed you two" in prompt and "night" in prompt
    assert (await store.messages_after(0))[-1].body == "night too"
    assert len(willow.prompts) == 1
    store.close()


@pytest.mark.parametrize("already_waiting", [False, True])
async def test_manual_wake_bypasses_delay(tmp_path, wake_sleeps, already_waiting):
    willow = Scripted(always("[[pass]]"))
    _, store, chat, engine, _ = make(tmp_path, {"willow": willow}, wake_delay=None)
    if already_waiting:
        await chat.post("alex", "waiting @willow")
        await asyncio.wait_for(wake_sleeps.get(), 1)

    await engine.wake("willow")
    await asyncio.wait_for(engine.idle(), 1)
    assert len(willow.prompts) == 1
    assert wake_sleeps.empty()
    store.close()


@pytest.mark.parametrize(
    ("action", "author"),
    [("stop", "alex"), ("quiet", "alex"), ("end", "rowan"), ("close", "alex")],
)
async def test_waiting_automatic_wake_can_be_cancelled(tmp_path, wake_sleeps, action, author):
    willow = Scripted(always("[[pass]]"))
    _, store, chat, engine, rec = make(tmp_path, {"willow": willow}, wake_delay=None)
    await chat.post(author, "waiting @willow")
    await asyncio.wait_for(wake_sleeps.get(), 1)

    if action == "stop":
        await engine.stop("willow")
    elif action == "quiet":
        await engine.set_quiet(True)
        await engine.set_quiet(False)
    elif action == "end":
        await chat.post("rowan", "goodnight", meta={"end": True})
        assert not await engine.round_open()
    else:
        await asyncio.wait_for(engine.close(), 1)

    await asyncio.wait_for(engine.idle(), 1)
    assert willow.prompts == []
    assert rec.of("activity") == rec.of("typing") == []
    assert await store.recent_runs("willow", 10) == []
    assert await store.get_cursor("willow") is None
    store.close()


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


@pytest.mark.parametrize(
    ("decision", "expected"),
    [("[[send]]", "zq-draft"), ("zq-rewritten", "zq-rewritten"), ("[[pass]]", None)],
)
async def test_recheck_uses_new_messages_and_draft_in_one_run(tmp_path, decision, expected):
    gate = asyncio.Event()
    willow = Scripted(lambda prompt, n: ["zq-draft", decision, "[[pass]]"][n - 1], gate=gate)
    _, store, chat, engine, _ = make(tmp_path, {"willow": willow})
    await chat.post("alex", "zq-one @willow")
    await asyncio.wait_for(willow.started.wait(), 1)
    await chat.post("alex", "zq-two @willow")
    await store.add_message("willow", "zq-own")
    last = await chat.post("alex", "zq-three @willow")
    gate.set()
    await engine.idle()
    initial, recheck = willow.prompts
    assert "zq-one" in initial and "zq-two" not in initial
    assert all(part in recheck for part in ["zq-two", "zq-three", "zq-draft"])
    assert "zq-own" not in recheck and "zq-one" not in recheck
    assert await store.get_cursor("willow") == last.id
    (run,) = await store.recent_runs("willow", 10)
    assert run["cost_usd"] == pytest.approx(0.02)
    trace = await store.run_trace(run["id"])
    generate, review, deliver = trace["steps"]
    assert [step["name"] for step in trace["steps"]] == ["generate", "recheck", "deliver"]
    assert [generate["prompt"], review["prompt"]] == [initial, recheck]
    assert [generate["cost_usd"], review["cost_usd"]] == [0.01, 0.01]
    assert 0 <= deliver["duration_ms"] <= trace["duration_ms"]
    posted = await store.messages_after(last.id)
    assert [m.body for m in posted] == ([] if expected is None else [expected])

    await chat.post("alex", "zq-four @willow")
    await engine.idle()
    assert "zq-four" in willow.prompts[2] and "zq-three" not in willow.prompts[2]
    store.close()


async def test_messages_arriving_during_recheck_wait_for_the_next_run(tmp_path):
    calls = asyncio.Queue()

    class Gated:
        async def run(self, prompt):
            release = asyncio.Event()
            calls.put_nowait((prompt, release))
            await release.wait()
            yield Final("[[send]]" if "What you were about to send:" in prompt else "hello")

    _, store, chat, engine, _ = make(tmp_path, {"willow": Gated()})
    await chat.post("alex", "zq-initial @willow")
    _, initial = await asyncio.wait_for(calls.get(), 1)
    await chat.post("alex", "zq-before-recheck @willow")
    initial.set()
    prompt, recheck = await asyncio.wait_for(calls.get(), 1)
    assert "zq-before-recheck" in prompt
    await chat.post("alex", "zq-during-recheck @willow")
    recheck.set()
    prompt, following = await asyncio.wait_for(calls.get(), 1)
    assert "zq-during-recheck" in prompt and "zq-before-recheck" not in prompt
    assert "What you were about to send:" not in prompt
    following.set()
    await asyncio.wait_for(engine.idle(), 1)
    assert len(await store.recent_runs("willow", 10)) == 2
    assert calls.empty()
    store.close()


@pytest.mark.parametrize("stop", [False, True])
async def test_failed_or_stopped_recheck_leaves_reviewed_messages_unread(tmp_path, stop):
    started = asyncio.Queue()

    class RecheckFails:
        async def run(self, prompt):
            release = asyncio.Event()
            started.put_nowait(release)
            await release.wait()
            if "What you were about to send:" in prompt:
                raise AdapterError("recheck failed")
            yield Final("draft")

    _, store, chat, engine, _ = make(tmp_path, {"willow": RecheckFails()})
    first = await chat.post("alex", "initial @willow")
    initial = await asyncio.wait_for(started.get(), 1)
    reviewed = await store.add_message("alex", "reviewed @willow")
    initial.set()
    recheck = await asyncio.wait_for(started.get(), 1)
    if stop:
        await engine.stop("willow")
    else:
        recheck.set()
    await asyncio.wait_for(engine.idle(), 1)
    assert await store.get_cursor("willow") == first.id
    assert await store.messages_after(reviewed.id) == []
    (run,) = await store.recent_runs("willow", 10)
    assert run["status"] == ("stopped" if stop else "error")
    trace = await store.run_trace(run["id"])
    assert [step["name"] for step in trace["steps"]] == ["generate", "recheck"]
    assert trace["steps"][1]["status"] == ("interrupted" if stop else "error")
    assert trace["steps"][1]["error"] == (None if stop else "recheck failed")
    replacement = Scripted(always("[[pass]]"))
    engine.adapters["willow"] = replacement
    await engine.wake("willow")
    await engine.idle()
    assert "reviewed @willow" in replacement.prompts[0]
    assert "initial @willow" not in replacement.prompts[0]
    assert await store.get_cursor("willow") == reviewed.id
    store.close()


async def test_initial_and_recheck_skim_keep_direct_messages_and_report_gaps(tmp_path):
    willow = Scripted(lambda prompt, n: "draft" if n == 1 else "[[send]]", gate=asyncio.Event())
    _, store, _, engine, _ = make(tmp_path, {"willow": willow}, unread_message_limit=30)
    parent = await store.add_message("willow", "my earlier bubble")

    async def fill(prefix):
        first = await store.add_message("alex", f"{prefix} older one")
        await store.add_message("alex", f"{prefix} tagged", meta={"mentions": ["willow"]})
        await store.add_message("alex", f"{prefix} reply", reply_to=parent.id)
        last = await store.add_message("alex", f"{prefix} older two")
        for index in range(30):
            latest = await store.add_message("alex", f"{prefix} latest {index}")
        return first.id, last.id, latest.id

    start = await fill("initial")
    await engine.wake("willow")
    await asyncio.wait_for(willow.started.wait(), 1)
    end = await fill("incoming")
    willow.gate.set()
    await engine.idle()

    batches = zip(("initial", "incoming"), (start, end), willow.prompts, strict=True)
    for prefix, bounds, prompt in batches:
        first, last, _ = bounds
        assert f"中间还有 2 条没细看（#{first}–#{last}）" in prompt
        kept = ("tagged", "reply", "latest 0", "latest 29")
        assert all(f"{prefix} {part}" in prompt for part in kept)
        assert f"{prefix} older" not in prompt
        assert f'(replying to #{parent.id} "my earlier bubble")' in prompt
    assert await store.get_cursor("willow") == end[-1]
    (run,) = await store.recent_runs("willow", 10)
    trace = await store.run_trace(run["id"])
    assert trace["skipped"] == {
        "generate": {"count": 2, "first_id": start[0], "last_id": start[1]},
        "recheck": {"count": 2, "first_id": end[0], "last_id": end[1]},
    }
    assert trace["look"] is None
    store.close()


@pytest.mark.parametrize("choice", ["keep", "initial", "incoming", "hidden", "missing"])
async def test_reply_marker_uses_visible_messages_and_only_the_first_bubble(
    tmp_path, wake_sleeps, choice
):
    def reply(prompt, number):
        if number == 1:
            return f"[[reply:#{initial.id}]] first\nsecond"
        if choice == "keep":
            return "[[send]]"
        target = {"initial": initial.id, "incoming": incoming.id, "hidden": parent.id}
        return f"[[reply:#{target.get(choice, 999)}]] first\nsecond"

    willow = Scripted(reply, gate=asyncio.Event())
    _, store, _, engine, rec = make(tmp_path, {"willow": willow})
    preview = "第一行\n" + "春" * 76
    parent = await store.add_message("willow", preview + "超出的内容")
    await store.set_cursor("willow", parent.id)
    initial = await store.add_message("alex", "initial", reply_to=parent.id)
    engine.hub.set_typing("alex", True)
    engine.hub.set_typing("rowan", True)
    await engine.wake("willow")
    await asyncio.wait_for(willow.started.wait(), 1)
    engine.hub.set_typing("alex", False)
    incoming = await store.add_message("alex", "incoming", reply_to=initial.id)
    willow.gate.set()
    _, release = await asyncio.wait_for(wake_sleeps.get(), 1)
    release.set()
    await engine.idle()

    generate, recheck = willow.prompts
    escaped = preview.replace("\n", "\\n")
    assert f'(replying to #{parent.id} "{escaped}…")' in generate
    assert "超出的内容" not in generate
    assert f'(replying to #{initial.id} "initial")' in recheck
    assert "Alex正在输入" in generate and "Alex正在输入" not in recheck
    for prompt in willow.prompts:
        assert "Willow正在输入" not in prompt and "Rowan正在输入" not in prompt
    expected = {"keep": initial.id, "initial": initial.id, "incoming": incoming.id}
    posted = await store.messages_after(incoming.id)
    assert [(m.body, m.reply_to) for m in posted] == [
        ("first", expected.get(choice)),
        ("second", None),
    ]
    assert [e["message"]["reply_to"] for e in rec.of("message.created")] == [
        expected.get(choice),
        None,
    ]
    store.close()


@pytest.mark.parametrize("incoming", [False, True])
async def test_typing_is_a_snapshot_and_does_not_trigger_a_recheck(tmp_path, incoming):
    willow = Scripted(always("hello"), gate=asyncio.Event())
    _, store, chat, engine, _ = make(tmp_path, {"willow": willow})
    await chat.post("alex", "hi @willow")
    await asyncio.wait_for(willow.started.wait(), 1)
    if incoming:
        await store.add_message("alex", "one more thing")
    engine.hub.set_typing("alex", True)
    willow.gate.set()
    await asyncio.wait_for(engine.idle(), 1)

    assert len(willow.prompts) == (2 if incoming else 1)
    assert "Alex正在输入" not in willow.prompts[0]
    if incoming:
        assert "Alex正在输入" in willow.prompts[1]
    assert (await store.messages_before(None, 1))[0].body == "hello"
    store.close()


@pytest.mark.parametrize("at_recheck", [False, True])
async def test_look_is_single_private_followup_with_historical_neighbours(tmp_path, at_recheck):
    class Looking:
        async def run(self, prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                if at_recheck:
                    await store.add_message("alex", "new for recheck")
                    yield Final("draft")
                else:
                    yield Final(f"[[look:#{wanted.id}]]")
            elif at_recheck and len(prompts) == 2:
                yield Final(f"[[look:#{wanted.id}]]")
            else:
                if at_recheck:
                    await store.add_message("alex", "arrived during look")
                yield Final(f"found it [[look:#1]][[reply:#{wanted.id}]]")

    prompts = []
    config, store, _, engine, _ = make(tmp_path, {"willow": Looking()})
    engine.config = config.model_copy(
        update={"run_log": config.run_log.model_copy(update={"message_thoughts": True})}
    )
    await store.add_message("alex", "historical neighbour")
    wanted = await store.add_message("alex", "historical target")
    await store.set_cursor("willow", wanted.id)
    unread = await store.add_message("alex", "new unread")
    await engine.wake("willow")
    await engine.idle()

    assert "historical target" not in prompts[0]
    assert all(word in prompts[-1] for word in ["historical target", "historical neighbour"])
    assert await store.get_cursor("willow") == unread.id + int(at_recheck)
    assert [body for author, body in await bodies(store) if author == "willow"] == ["found it"]
    (run,) = await store.recent_runs("willow", 10)
    trace = await store.run_trace(run["id"])
    assert trace["skipped"] == {}
    assert trace["look"] == {"message_id": wanted.id, "found": True}
    names = ["generate"]
    if at_recheck:
        names.append("recheck")
    names += ["look", "deliver"]
    assert [step["name"] for step in trace["steps"]] == names
    message = await store.get_message(run["message_id"])
    assert message.reply_to == wanted.id
    assert message.meta["run_id"] == run["id"]
    assert message.meta["thought_ms"] == sum(
        step["duration_ms"] for step in trace["steps"] if step["name"] != "deliver"
    )
    store.close()


async def test_new_session_switches_after_success_and_pins_followups(tmp_path):
    calls = []

    class Stateful:
        async def run(self, prompt):
            raise AssertionError("expected session-aware invocation")
            yield

        async def run_session(self, prompt, session_id):
            calls.append(session_id)
            if len(calls) == 1:
                yield Final("[[pass]]", session_id="old")
            elif len(calls) == 2:
                raise AdapterError("first attempt failed")
            elif len(calls) == 3:
                await store.add_message("alex", "new while typing")
                yield Final("draft", session_id="new")
            else:
                assert await store.agent_session("willow") == ("new", "old")
                yield Final("[[pass]]", session_id="new")

    config, store, _, engine, _ = make(tmp_path, {"willow": Stateful()})
    cli = CodexCliAdapter(type="codex_cli", session_id="old")
    members = [
        member.model_copy(update={"adapter": cli}) if member.id == "willow" else member
        for member in config.members
    ]
    engine.config = config.model_copy(update={"members": members})
    await engine.wake("willow")
    await engine.idle()
    assert await store.agent_session("willow") == ("old", None)
    await engine.wake("willow", new_session=True)
    await engine.idle()
    assert await store.agent_session("willow") == ("old", None)
    await engine.wake("willow", new_session=True)
    await engine.idle()
    await engine.wake("willow")
    await engine.idle()
    assert calls == ["old", None, None, "new", "new"]
    data_dir = engine.config.server.data_dir
    store.close()
    reopened = Store(data_dir)
    assert await reopened.agent_session("willow") == ("new", "old")
    await reopened.set_agent_session("willow", "old", fallback=None)
    assert await reopened.agent_session("willow") == ("old", "new")
    reopened.close()


def test_split_bubbles_preserves_code_keeps_ellipses_and_merges_overflow():
    code = "```python\nprint('。')\n\n  indented\n```"
    body = f"  第一条。 \n\n{code}\n等等。。。\n等等…\n5\n6\n7\n8。\n9\n10"
    assert split_bubbles(body) == ["第一条", code, "等等。。。", "等等…", "5", "6", "7", "8\n9\n10"]


@pytest.mark.parametrize("streaming", [False, True])
async def test_bubbles_share_run_and_wake_union_after_last(tmp_path, wake_sleeps, streaming):
    long = "长" * 50
    reply = f"第一条 @rowan。\n短\n{long} @elm [[react:😂]]"

    class Burst:
        async def run(self, prompt):
            if streaming:
                yield Delta(reply)
            yield Final(reply)

    others = {aid: Scripted(always("[[react:💥]]")) for aid in ["rowan", "ash", "elm"]}
    _, store, chat, engine, rec = make(
        tmp_path, {**others, "willow": Burst()}, extra_agents=("ash", "elm")
    )
    first = await chat.post("ash", "start @willow")
    delay, release = await asyncio.wait_for(wake_sleeps.get(), 1)
    assert delay == 1
    assert [m.body for m in await store.messages_after(first.id)] == ["第一条 @rowan"]
    assert engine.hub.activity() == {"willow": "typing"}
    assert all(not adapter.prompts for adapter in others.values())
    release.set()
    delay, release = await asyncio.wait_for(wake_sleeps.get(), 1)
    assert delay == 6
    assert engine.hub.activity() == {"willow": "typing"}
    assert all(not adapter.prompts for adapter in others.values())
    release.set()
    await asyncio.wait_for(engine.idle(), 1)

    assert rec.of("message.delta") == []
    created = rec.of("message.created")[1:]
    assert [event["message"]["body"] for event in created] == [
        "第一条 @rowan",
        "短",
        f"{long} @elm",
    ]
    (run,) = await store.recent_runs("willow", 10)
    assert {event["run_id"] for event in created} == {run["id"]}
    assert run["message_id"] == created[-1]["message"]["id"]
    assert await store.agent_turns_on(engine._today()) == 1
    assert (await store.get_message(first.id)).reactions == {"😂": ["willow"]}
    assert not others["ash"].prompts
    assert all(len(others[aid].prompts) == 1 for aid in ["elm", "rowan"])
    store.close()


@pytest.mark.parametrize("action", ["finish", "stop", "quiet", "close"])
async def test_end_only_applies_after_last_bubble(tmp_path, wake_sleeps, action):
    willow = Scripted(always("first。\nlast [[end]]"))
    rowan = Scripted(always("[[pass]]"))
    _, store, chat, engine, _ = make(tmp_path, {"willow": willow, "rowan": rowan})
    await chat.post("rowan", "start @willow")
    delay, release = await asyncio.wait_for(wake_sleeps.get(), 1)
    assert delay == pytest.approx(1.28)
    assert await engine.round_open()
    if action == "finish":
        release.set()
    elif action == "stop":
        await engine.stop("willow")
    elif action == "quiet":
        await engine.set_quiet(True)
        await engine.set_quiet(False)
    else:
        await asyncio.wait_for(engine.close(), 1)
    await asyncio.wait_for(engine.idle(), 1)

    assert rowan.prompts == []
    assert engine.hub.activity() == {}
    assert await store.agent_turns_on(engine._today()) == 1
    assert (await store.agent_stats("willow", engine._today()))["turns_today"] == 1
    messages = await store.messages_after(1)
    assert messages[0].body == "first" and "end" not in messages[0].meta
    (run,) = await store.recent_runs("willow", 10)
    assert run["message_id"] == messages[-1].id
    if action == "finish":
        assert len(messages) == 2 and messages[-1].meta["end"] is True
        assert not await engine.round_open()
        assert run["status"] == "ok"
    else:
        assert len(messages) == 1 and await engine.round_open()
        assert run["status"] == ("stopped" if action == "stop" else "interrupted")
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
    assert len(rowan.prompts) == 2 and "goodnight" in rowan.prompts[1]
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
    assert len(willow.prompts) == 2 and len(rowan.prompts) == 3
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


async def test_streaming_sends_activity_and_one_committed_message(tmp_path):
    willow = Scripted(always("hello there friend"), chunks=3)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await chat.post("alex", "hi @willow")
    await engine.idle()
    assert rec.of("message.delta") == []
    (created,) = [e for e in rec.of("message.created") if e["message"]["author"] == "willow"]
    (run,) = await store.recent_runs("willow", 10)
    assert created["run_id"] == run["id"]
    assert created["message"]["body"] == "hello there friend"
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


async def test_cumulative_cost_becomes_per_run_delta(tmp_path):
    results = iter([("a", 20.0), ("b", 21.0), ("a", 20.4), ("a", 20.45)])

    class CumulativeCost:
        async def run(self, prompt):
            session, total = next(results)
            yield CliEvent(
                {"type": "result"},
                usage={"input_tokens": 9},
                session_id=session,
                cumulative_cost_usd=total,
            )
            if total == 20.4:
                raise AdapterError("budget exhausted")
            yield Final("hi", cost_usd=total, cost_is_cumulative=True)

    _, store, chat, engine, _ = make(tmp_path, {"willow": CumulativeCost()})
    for i in range(4):
        await chat.post("alex", f"q{i} @willow")
        await engine.idle()

    def costs(db):
        return [r[0] for r in db.execute("SELECT cost_usd FROM wake_runs ORDER BY id")]

    assert await store._run(costs) == [None, None, pytest.approx(0.4), pytest.approx(0.05)]
    failure = await store.run_trace(3)
    assert failure["run"]["error"] == "budget exhausted"
    (step,) = failure["steps"]
    assert step["reported_total_cost_usd"] == 20.4
    assert step["usage"] == {"input_tokens": 9}
    assert step["events"][0]["data"] == {"type": "result"}
    store.close()


@pytest.mark.parametrize(
    ("chunks", "shown"),
    [
        (["[[pass]]"], ""),
        (["[[", "pa", "ss]]"], ""),
        (["  \n", "[[pass]]", "\n"], "  \n\n"),
        (["good", "night [[e", "nd]]"], "goodnight "),
        (["[[l", "ook:#", "42]]"], ""),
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


async def test_agent_reactions_resolve_ids_and_last_new_message(tmp_path):
    willow = Scripted(always("yes [[react:😂]][[react:#1 ☕]][[react:#999 😂]][[react:💥]]"))
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await store.add_message("alex", "old")
    await store.add_message("rowan", "newest from others")
    await store.add_message("willow", "own latest message")
    await engine.wake("willow")
    await engine.idle()
    messages = await store.messages_after(0)
    assert [m.reactions for m in messages] == [{"☕": ["willow"]}, {"😂": ["willow"]}, {}, {}]
    assert messages[-1].body == "yes"
    assert len(rec.of("reaction.updated")) == 2
    assert rec.of("message.delta") == []
    assert "(allowed: ❤️ 😂 👍 🥺 🌙 ☕)" in willow.prompts[0]
    store.close()


async def test_reaction_only_reply_is_quiet_and_uses_no_turn(tmp_path):
    willow = Scripted(always("[[react:😂]][[react:#1 😂]]"), chunks=20)
    rowan = Scripted(always("[[pass]]"))
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow, "rowan": rowan})
    await chat.post("rowan", "hi @willow")
    await engine.idle()
    assert await bodies(store) == [("rowan", "hi @willow")]
    assert rowan.prompts == []
    assert rec.of("message.delta") == []
    assert len(rec.of("reaction.updated")) == 1
    assert len(rec.of("message.discarded")) == 1
    assert await store.agent_turns_on(engine._today()) == 0
    assert await store.get_cursor("willow") == 1
    assert (
        await store._run(lambda db: db.execute("SELECT status FROM wake_runs").fetchone()[0])
        == "pass"
    )
    assert [e["members"] for e in rec.of("activity")] == [{"willow": "thinking"}, {}]
    store.close()


async def test_status_only_reply_is_quiet_and_uses_no_turn(tmp_path):
    willow = Scripted(always("[[status:看书]]"), chunks=20)
    rowan = Scripted(always("[[pass]]"))
    _, store, chat, engine, rec = make(tmp_path, {"willow": willow, "rowan": rowan})
    try:
        await chat.post("rowan", "hi @willow")
        await engine.idle()
        (event,) = rec.of("member.updated")
        assert event["member"]["status"]["text"] == "看书"
        assert [e["members"] for e in rec.of("activity")] == [{"willow": "thinking"}, {}]
        assert await bodies(store) == [("rowan", "hi @willow")]
        assert await store.agent_turns_on(engine._today()) == 0
        assert rowan.prompts == []
        await engine.wake("willow")
        await engine.idle()
        assert rec.of("member.updated") == [event]
        assert "我现在的状态：「看书」。" in willow.prompts[-1]
    finally:
        await engine.close()
        store.close()


@pytest.mark.parametrize(("decision", "status"), [("[[send]]", "原稿"), ("[[pass]]", None)])
async def test_only_the_accepted_draft_can_set_status(tmp_path, decision, status):
    gate = asyncio.Event()
    willow = Scripted(lambda prompt, n: ("[[status:原稿]]", decision)[n - 1], gate=gate)
    _, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    try:
        await chat.post("alex", "first @willow")
        await asyncio.wait_for(willow.started.wait(), 1)
        await chat.post("alex", "second @willow")
        assert rec.of("member.updated") == []
        gate.set()
        await engine.idle()
        assert engine.members.status_text("willow") == status
        assert len(rec.of("member.updated")) == (0 if status is None else 1)
    finally:
        await engine.close()
        store.close()


async def test_agent_reactions_never_toggle_off_and_invalid_reactions_are_ignored(tmp_path):
    willow = Scripted(always("[[react:#1 😂]][[react:#999 ☕]][[react:💥]]"), chunks=30)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    for i in range(2):
        await chat.post("alex", f"hi {i} @willow")
        await engine.idle()
    assert (await store.get_message(1)).reactions == {"😂": ["willow"]}
    assert len(rec.of("reaction.updated")) == 1
    assert rec.of("message.delta") == []
    assert len(rec.of("message.discarded")) == 2
    store.close()


async def test_reaction_with_body_counts_as_normal_agent_reply(tmp_path):
    willow = Scripted(always("hello [[react:😂]] [[end]]"), chunks=30)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await chat.post("rowan", "hi @willow")
    await engine.idle()
    assert await store.agent_turns_on(engine._today()) == 1
    assert (await store.messages_after(0))[-1].body == "hello"
    assert not await engine.round_open()
    store.close()


async def test_activity_thinking_then_typing_then_idle(tmp_path):
    gate = asyncio.Event()
    willow = Scripted(always("hello"), gate=gate, chunks=3)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await chat.post("alex", "hi @willow")
    # The fake adapter records its prompt only once the thinking state is set.
    await asyncio.wait_for(willow.started.wait(), 1)
    assert engine.hub.activity() == {"willow": "thinking"}
    assert engine.hub.typing() == ["willow"]
    gate.set()
    await engine.idle()
    assert [e["members"] for e in rec.of("activity")] == [
        {"willow": "thinking"},
        {"willow": "typing"},
        {},
    ]
    typing_event = next(e for e in rec.of("activity") if e["members"] == {"willow": "typing"})
    assert rec.events.index(typing_event) < rec.events.index(rec.of("message.created")[-1])
    assert engine.hub.activity() == {}
    assert engine.hub.typing() == []
    store.close()


@pytest.mark.parametrize("reply", ["[[pass]]", AdapterError("boom"), RuntimeError("unexpected")])
async def test_activity_clears_on_silence_or_failure(tmp_path, reply):
    willow = Scripted(always(reply), chunks=10)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await chat.post("alex", "hi @willow")
    await engine.idle()
    assert [e["members"] for e in rec.of("activity")] == [{"willow": "thinking"}, {}]
    assert engine.hub.activity() == {}
    assert engine.hub.typing() == []
    assert len(rec.of("message.discarded")) == 1
    store.close()


async def test_activity_clears_on_timeout_and_shutdown(tmp_path):
    for cancel in (False, True):
        willow = Scripted(always("late"), gate=asyncio.Event())
        config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
        object.__setattr__(config.member("willow").adapter, "timeout_seconds", 0.05)
        await chat.post("alex", "hi @willow")
        await asyncio.wait_for(willow.started.wait(), 1)
        if cancel:
            await engine.close()
        else:
            await engine.idle()
        assert [e["members"] for e in rec.of("activity")] == [{"willow": "thinking"}, {}]
        assert engine.hub.activity() == {}
        assert engine.hub.typing() == []
        assert len(rec.of("message.discarded")) == 1
        assert await store._run(
            lambda db: db.execute("SELECT status FROM wake_runs ORDER BY id DESC").fetchone()[0]
        ) == ("interrupted" if cancel else "timeout")
        store.close()


@pytest.mark.parametrize("reply", ["[[react:💥]]", "[[react:#999 😂]]"])
async def test_invalid_reaction_only_reply_stays_silent_and_free(tmp_path, reply):
    willow = Scripted(always(reply), chunks=20)
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await chat.post("rowan", "hi @willow")
    await engine.idle()
    assert await bodies(store) == [("rowan", "hi @willow")]
    assert rec.of("reaction.updated") == []
    assert rec.of("message.delta") == []
    assert len(rec.of("message.discarded")) == 1
    assert await store.agent_turns_on(engine._today()) == 0
    store.close()


async def test_human_reaction_does_not_wake_agents_or_open_round(tmp_path):
    willow = Scripted(always("should not run"))
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    message = await store.add_message("rowan", "old")
    await store.set_state("round_open", "0")
    await chat.react("alex", message.id, "😂", toggle=True)
    await chat.react("alex", message.id, "😂", toggle=True)
    await engine.idle()
    assert willow.prompts == []
    assert not await engine.round_open()
    assert await store.agent_turns_on(engine._today()) == 0
    assert [e["reactions"] for e in rec.of("reaction.updated")] == [{"😂": ["alex"]}, {}]
    store.close()


async def test_activity_clears_if_stream_fails_after_private_delta(tmp_path):
    class BrokenStream:
        async def run(self, prompt):
            yield Delta("partial")
            raise AdapterError("stream broke")

    config, store, chat, engine, rec = make(tmp_path, {"willow": BrokenStream()})
    await chat.post("alex", "hi @willow")
    await engine.idle()
    assert [e["members"] for e in rec.of("activity")] == [
        {"willow": "thinking"},
        {"willow": "typing"},
        {},
    ]
    assert rec.of("message.delta") == []
    assert len(rec.of("message.discarded")) == 1
    assert await bodies(store) == [("alex", "hi @willow")]
    assert engine.hub.typing() == []
    store.close()


async def test_agent_reaction_tolerates_missing_variation_selector(tmp_path):
    willow = Scripted(always("[[react:❤]]"))
    config, store, chat, engine, rec = make(tmp_path, {"willow": willow})
    await store.add_message("alex", "love this")
    await engine.wake("willow")
    await engine.idle()
    (message,) = await store.messages_after(0)
    assert message.reactions == {"❤️": ["willow"]}
    store.close()


@pytest.mark.parametrize("streaming", [False, True])
async def test_stop_drops_draft_and_queued_wake_but_keeps_unseen_messages(tmp_path, streaming):
    class Stoppable:
        ready = asyncio.Event()
        cancelled = False

        async def run(self, prompt):
            try:
                if streaming:
                    yield Delta("draft")
                self.ready.set()
                await asyncio.Event().wait()
            finally:
                self.cancelled = True

    willow = Stoppable()
    _, store, chat, engine, rec = make(tmp_path, {"willow": willow}, turns=1)
    first = await chat.post("rowan", "zq-seen @willow")
    await asyncio.wait_for(willow.ready.wait(), 1)
    assert engine.hub.activity() == {"willow": "typing" if streaming else "thinking"}
    assert await store.agent_turns_on(engine._today()) == 1
    assert (await engine.stats_snapshot())["limits"]["turns_used_today"] == 0
    assert await store.recent_runs("willow", 10) == []

    await chat.post("alex", "zq-unseen @willow")
    await engine.stop("willow")
    await engine.stop("willow")
    await engine.idle()
    (stopped,) = await store.recent_runs("willow", 10)
    assert willow.cancelled
    assert stopped["status"] == "stopped" and stopped["trigger"] == "agent"
    assert stopped["message_id"] is None and stopped["error"] is None
    assert rec.of("message.discarded") == [
        {
            "type": "message.discarded",
            "run_id": stopped["id"],
            "author": "willow",
            "reason": "stopped",
        }
    ]
    assert rec.of("message.delta") == []
    assert len(await store.messages_after(0)) == 2
    assert await store.get_cursor("willow") == first.id
    assert engine.hub.activity() == {} and engine.hub.typing() == []
    stats = rec.of("agent.stats")[0]["stats"]
    assert stats["runs_today"] == 1 and stats["turns_today"] == 0
    assert stats["last_run"]["status"] == "stopped"
    assert rec.of("limits") == []
    assert await store.agent_turns_on(engine._today()) == 0

    replacement = Scripted(always("[[pass]]"))
    engine.adapters["willow"] = replacement
    await engine.stop("willow")  # Idle stop must leave the cursor and stats alone.
    assert await store.get_cursor("willow") == first.id
    assert len(rec.of("agent.stats")) == 1
    await chat.post("rowan", "zq-next @willow")
    await engine.idle()
    (prompt,) = replacement.prompts
    assert "zq-seen" not in prompt and "zq-unseen" in prompt and "zq-next" in prompt
    assert rec.of("limits") == [
        {"type": "limits", "limits": {"turns_per_day": 1, "turns_used_today": 1}}
    ]
    store.close()


@pytest.mark.parametrize("unmute_before_reply", [False, True])
async def test_quiet_drops_queued_wakes_and_suppresses_in_flight_replies(
    tmp_path, unmute_before_reply
):
    gate = asyncio.Event()
    willow = Scripted(always("late reply @rowan"), gate=gate)
    rowan = Scripted(always("[[pass]]"))
    _, store, chat, engine, rec = make(tmp_path, {"willow": willow, "rowan": rowan})
    await chat.post("alex", "first @willow")
    await asyncio.wait_for(willow.started.wait(), 1)
    await chat.post("alex", "queued @willow")
    await engine.wake("willow")
    await engine.set_quiet(True)
    await chat.post("alex", "zq-muted")
    if unmute_before_reply:
        await engine.set_quiet(False)
    gate.set()
    await engine.idle()
    if not unmute_before_reply:
        await engine.set_quiet(False)
        await engine.idle()
    assert len(willow.prompts) == 2 and "zq-muted" in willow.prompts[1]
    assert rowan.prompts == []
    assert (await bodies(store))[-2:] == [("alex", "zq-muted"), ("willow", "late reply @rowan")]
    assert [event["room"]["quiet"] for event in rec.of("room.updated")] == [True, False]

    await chat.post("alex", "fresh @rowan")
    await engine.idle()
    assert len(rowan.prompts) == 1 and "zq-muted" in rowan.prompts[0]
    store.close()


async def test_manual_wake_coalesces_and_runs_in_quiet_with_no_unread_messages(tmp_path):
    gate = asyncio.Event()
    willow = Scripted(always("[[pass]]"), gate=gate)
    rowan = Scripted(always("[[pass]]"))
    _, store, chat, engine, rec = make(tmp_path, {"willow": willow, "rowan": rowan}, turns=0)
    await engine.set_quiet(True)
    await chat.post("alex", "zq-context")
    await engine.wake("willow")
    await asyncio.wait_for(willow.started.wait(), 1)
    await engine.wake("willow")
    await engine.wake("willow")
    gate.set()
    await engine.idle()
    assert len(willow.prompts) == 2
    assert all("zq-context" in prompt for prompt in willow.prompts)
    assert rowan.prompts == []
    stats = (await engine.stats_snapshot())["agents"]["willow"]
    assert stats["runs_today"] == 2 and stats["turns_today"] == 0
    assert stats["cost_today_usd"] == pytest.approx(0.02)
    assert stats["last_run"]["trigger"] == "human"
    assert len(rec.of("agent.stats")) == 2 and rec.of("limits") == []
    store.close()


async def test_manual_wake_runs_in_empty_room(tmp_path):
    willow = Scripted(always("[[react:😂]]"))
    _, store, _, engine, _ = make(tmp_path, {"willow": willow}, turns=0)
    await engine.wake("willow")
    await engine.idle()
    (run,) = await store.recent_runs("willow", 10)
    assert run["status"] == "pass"
    assert await store.get_cursor("willow") is None
    store.close()
