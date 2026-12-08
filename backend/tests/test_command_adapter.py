import asyncio
import sys
import time
from pathlib import Path

import pytest

from lounge.adapters import AdapterError, CliEvent, Delta, Final, build_adapter
from lounge.adapters.subprocess_util import Process
from lounge.config import CommandAdapter as CommandAdapterConfig

FAKE = str(Path(__file__).with_name("fake_agent.py"))
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def adapter(mode):
    return build_adapter(
        CommandAdapterConfig(type="command", argv=[sys.executable, "-I", FAKE, mode])
    )


async def collect(a, prompt="hi"):
    return [e async for e in a.run(prompt)]


async def test_streams_and_finishes():
    events = await collect(adapter("echo"), "line one\nline two")
    assert len([e for e in events if isinstance(e, Delta)]) > 1
    assert events[-2] == CliEvent({"type": "process.exit", "returncode": 0, "stderr": ""})
    assert isinstance(events[-1], Final)
    assert events[-1].text.strip() == "heard: line two"


async def test_multibyte_split_across_reads():
    events = await collect(adapter("utf8"))
    assert events[-1].text == "你好，客厅 🛋️"
    assert "�" not in "".join(e.text for e in events if isinstance(e, Delta))


async def test_nonzero_exit_raises_with_stderr():
    with pytest.raises(AdapterError, match="exited with 3: something broke"):
        await collect(adapter("fail"))


async def test_missing_executable():
    a = build_adapter(CommandAdapterConfig(type="command", argv=["/nonexistent/agent"]))
    with pytest.raises(AdapterError, match="could not start"):
        await collect(a)


async def test_cancellation_kills_the_process():
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(collect(adapter("sleep")), 0.5)
    assert time.monotonic() - start < 5


async def test_cancellation_while_feeding_stdin_kills_the_process(monkeypatch):
    spawned = asyncio.Event()
    spawn = asyncio.create_subprocess_exec

    async def notify_spawn(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        spawned.set()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", notify_spawn)
    process = Process([sys.executable, "-I", "-c", "import time; time.sleep(30)"], "x" * 2_000_000)

    async def enter():
        async with process:
            pytest.fail("a child that never reads stdin should leave the write blocked")

    task = asyncio.create_task(enter())
    await asyncio.wait_for(spawned.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.proc.returncode is not None
