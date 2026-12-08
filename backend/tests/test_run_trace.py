import asyncio
import json
from contextlib import closing

import pytest

from lounge.config import RunLogConfig
from lounge.store import Store
from lounge.wake.trace import MAX_TRACE_BYTES, RunTrace


def test_trace_caps_serialized_payload_and_preserves_accounting():
    trace = RunTrace()
    prompt = "你好🛋️" * MAX_TRACE_BYTES
    with trace.step("generate", prompt) as step:
        step.event({"type": "tool_use", "command": "pwd"})
        step.event({"type": "tool_result", "output": "x" * MAX_TRACE_BYTES})
        for _ in range(1000):
            step.event({"type": "stream_event", "text": "x" * 2000})
        step.data["usage"] = {"input_tokens": 1, "cache_read_input_tokens": 0}
        step.data["cost_usd"] = 0.01
    with pytest.raises(ValueError), trace.step("recheck", "new messages"):
        raise ValueError("故障" * 1000)
    payload = trace.dump(finished=True)
    assert len(payload.encode("utf-8")) <= MAX_TRACE_BYTES
    data = json.loads(payload)
    assert data["truncated"] is True
    generate, recheck = data["steps"]
    assert generate["prompt_bytes"] == len(prompt.encode("utf-8"))
    assert generate["prompt_truncated"] and prompt.startswith(generate["prompt"])
    assert generate["events"][0]["data"]["command"] == "pwd"
    assert generate["events_omitted"] > 0
    assert generate["usage"] == {"input_tokens": 1, "cache_read_input_tokens": 0}
    assert generate["cost_usd"] == 0.01
    assert recheck["prompt"] == "new messages"
    assert recheck["error"].startswith("故障")


@pytest.mark.parametrize("retention_runs", [None, 1])
def test_trace_retention_preserves_runs_and_active_traces(tmp_path, retention_runs):
    config = RunLogConfig(retention_runs=retention_runs)
    payload = RunTrace().dump(finished=True)

    async def record(store):
        old = await store.start_run("a", "human", "2026-12-08")
        await store.finish_run(old, "pass", trace=payload)
        if retention_runs is None:
            await store._run(
                lambda db: db.execute(
                    "UPDATE wake_runs SET started_at = '2020-01-01' WHERE id = ?", (old,)
                )
            )
        active = await store.start_run("a", "human", "2026-12-08")
        await store.save_run_trace(active, RunTrace().dump())
        current = await store.start_run("b", "human", "2026-12-08")
        await store.finish_run(current, "ok", trace=payload)
        return old, active, current

    with closing(Store(tmp_path, config)) as store:
        old, active, current = asyncio.run(record(store))
        assert asyncio.run(store.run_trace(active))["run"]["status"] == "running"

    async def verify(store):
        await store.mark_stale_runs()
        await store.prune_run_traces()
        assert await store.run_trace(old) is None
        assert (await store.run_trace(current))["run"]["status"] == "ok"
        trace = await store.run_trace(active)
        if retention_runs is None:
            assert trace["run"]["status"] == "interrupted" and trace["duration_ms"] is None
        else:
            assert trace is None
        assert {run["id"] for run in await store.recent_runs("a", 10)} == {old, active}

    with closing(Store(tmp_path, config)) as store:
        asyncio.run(verify(store))


def test_claude_session_baseline_survives_restart(tmp_path):
    with closing(Store(tmp_path)) as store:
        assert asyncio.run(store.claude_cost_delta("first", 2.0)) is None
        assert asyncio.run(store.claude_cost_delta("next", 5.0)) is None
    with closing(Store(tmp_path)) as store:
        assert asyncio.run(store.claude_cost_delta("first", 2.5)) == 0.5
        assert asyncio.run(store.claude_cost_delta("next", 1.0)) is None
        assert asyncio.run(store.claude_cost_delta("next", 1.25)) == 0.25
