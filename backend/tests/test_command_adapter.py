import asyncio
import sys
import time
from pathlib import Path

import pytest

from lounge.adapters import AdapterError, Delta, Final, build_adapter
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
    assert all(isinstance(e, Delta) for e in events[:-1]) and len(events) > 2
    assert isinstance(events[-1], Final)
    assert events[-1].text.strip() == "heard: line two"


async def test_multibyte_split_across_reads():
    events = await collect(adapter("utf8"))
    assert events[-1].text == "你好，客厅 🛋️"
    assert "�" not in "".join(e.text for e in events[:-1])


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
