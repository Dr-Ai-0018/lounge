"""Claude/Codex adapters against fake executables that mimic the CLIs' output."""

import json
import sys
from pathlib import Path
from uuid import UUID

import pytest

from lounge.adapters import AdapterError, CliEvent, Delta, Final, build_adapter
from lounge.adapters.claude_cli import build_argv as claude_argv
from lounge.config import ClaudeCliAdapter, CodexCliAdapter

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def fake_exe(tmp_path: Path, body: str) -> str:
    """Write an executable python script; it gets argv and the prompt on stdin."""
    path = tmp_path / "fake-cli"
    path.write_text(f"#!{sys.executable} -I\nimport json, sys, os\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


async def collect(adapter, prompt="hello"):
    return [e async for e in adapter.run(prompt)]


def stream(text):
    return json.dumps(
        {
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
        }
    )


CLAUDE_OK = f"""
prompt = sys.stdin.read()
open(os.environ["ARGV_LOG"], "w").write(json.dumps({{"argv": sys.argv[1:], "prompt": prompt,
                                                    "cwd": os.getcwd()}}))
print(json.dumps({{"type": "system", "subtype": "init"}}))
print("not json")
print({stream("Hel")!r}); print({stream("lo")!r})
print(json.dumps({{"type": "assistant", "message": {{"content": [
    {{"type": "tool_use", "name": "Bash", "input": {{"command": "pwd"}}}}
]}}}}))
print(json.dumps({{"type": "user", "message": {{"content": [
    {{"type": "tool_result", "content": "/test"}}
]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
                  "result": "Hello", "total_cost_usd": 0.0123, "session_id": "sess-1",
                  "usage": {{"input_tokens": 5, "output_tokens": 2,
                             "cache_read_input_tokens": 10, "cache_creation_input_tokens": 3}}}}))
"""


async def test_claude_streams_deltas_and_uses_result(tmp_path, monkeypatch):
    log = tmp_path / "argv.json"
    monkeypatch.setenv("ARGV_LOG", str(log))
    cfg = ClaudeCliAdapter(
        type="claude_cli",
        session_id="sess-1",
        max_budget_usd=0.5,
        executable=fake_exe(tmp_path, CLAUDE_OK),
        cwd=tmp_path,
    )
    events = await collect(build_adapter(cfg), "the prompt")
    assert [e.text for e in events if isinstance(e, Delta)] == ["Hel", "lo"]
    assert events[-1] == Final(
        "Hello", cost_usd=0.0123, cost_is_cumulative=True, session_id="sess-1"
    )
    cli = {e.data["type"]: e for e in events if isinstance(e, CliEvent)}
    assert cli["assistant"].data["message"]["content"][0]["input"]["command"] == "pwd"
    assert cli["user"].data["message"]["content"][0]["content"] == "/test"
    assert cli["result"].session_id == "sess-1"
    assert cli["result"].cumulative_cost_usd == 0.0123
    assert cli["result"].usage == {
        "input_tokens": 5,
        "output_tokens": 2,
        "cache_read_input_tokens": 10,
        "cache_write_input_tokens": 3,
    }
    seen = json.loads(log.read_text())
    assert seen["prompt"] == "the prompt"
    assert seen["cwd"] == str(tmp_path)
    assert seen["argv"][:3] == ["-p", "--resume", "sess-1"]
    assert "--verbose" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--max-budget-usd") + 1] == "0.5"
    assert seen["argv"][seen["argv"].index("--tools") + 1] == ""


def test_claude_budget_is_optional():
    cfg = ClaudeCliAdapter(type="claude_cli", session_id="s")
    assert "--max-budget-usd" not in claude_argv(cfg, "s", new=False)


def test_claude_allow_tools_drops_restrictions():
    cfg = ClaudeCliAdapter(type="claude_cli", session_id="s", max_budget_usd=1, allow_tools=True)
    argv = claude_argv(cfg, "s", new=False)
    assert "--tools" not in argv and "--strict-mcp-config" not in argv


@pytest.mark.parametrize("reported_id", ["fork-id", "source"])
async def test_claude_keepalive_forks_without_persistence(tmp_path, monkeypatch, reported_id):
    log = tmp_path / "argv.json"
    monkeypatch.setenv("ARGV_LOG", str(log))
    cfg = ClaudeCliAdapter(
        type="claude_cli",
        cwd=tmp_path,
        extra_args=["--model", "sonnet"],
        executable=fake_exe(tmp_path, CLAUDE_OK.replace('"sess-1"', repr(reported_id))),
    )
    adapter = build_adapter(cfg)
    if reported_id == "source":
        with pytest.raises(AdapterError, match="independent fork session"):
            async for _ in adapter.run_keepalive("续缓存", "source"):
                pass
    else:
        events = [event async for event in adapter.run_keepalive("续缓存", "source")]
        assert events[-1] == Final(
            "Hello", cost_usd=0.0123, cost_is_cumulative=True, session_id="fork-id"
        )
    invocation = json.loads(log.read_text())
    assert invocation["argv"] == claude_argv(cfg, "source", new=False)[1:] + [
        "--fork-session",
        "--no-session-persistence",
    ]
    assert invocation["prompt"] == "续缓存"


@pytest.mark.parametrize("confirm", [True, False])
async def test_claude_preallocates_and_confirms_a_fresh_uuid(tmp_path, monkeypatch, confirm):
    log = tmp_path / "argv.json"
    monkeypatch.setenv("ARGV_LOG", str(log))
    body = CLAUDE_OK
    if confirm:
        body = body.replace('"sess-1"', 'sys.argv[sys.argv.index("--session-id") + 1]')
    adapter = build_adapter(
        ClaudeCliAdapter(
            type="claude_cli", session_id="configured", executable=fake_exe(tmp_path, body)
        )
    )
    if confirm:
        events = [e async for e in adapter.run_session("fresh", None)]
        assert events[-1].session_id == json.loads(log.read_text())["argv"][2]
        assert UUID(events[-1].session_id).version == 4
    else:
        with pytest.raises(AdapterError, match="did not confirm"):
            async for _ in adapter.run_session("fresh", None):
                pass
    argv = json.loads(log.read_text())["argv"]
    assert argv[:2] == ["-p", "--session-id"]
    assert "--resume" not in argv and "configured" not in argv


@pytest.mark.parametrize(
    ("body", "match"),
    [
        (
            'print(json.dumps({"type": "result", "subtype": "error_max_budget_usd",'
            ' "is_error": True, "total_cost_usd": 0.5}))',
            "error_max_budget_usd",
        ),
        ('sys.stderr.write("No conversation found\\n"); sys.exit(1)', "No conversation found"),
    ],
)
async def test_claude_failures(tmp_path, body, match):
    cfg = ClaudeCliAdapter(
        type="claude_cli", session_id="s", max_budget_usd=0.1, executable=fake_exe(tmp_path, body)
    )
    with pytest.raises(AdapterError, match=match):
        await collect(build_adapter(cfg))


CODEX_OK = """
prompt = sys.stdin.read()
args = sys.argv[1:]
open(os.environ["ARGV_LOG"], "w").write(json.dumps({"argv": args, "prompt": prompt}))
out = args[args.index("-o") + 1]
print(json.dumps({"type": "thread.started", "thread_id": "t"}))
print(json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "hmm"}}))
print(json.dumps({"type": "item.completed", "item": {"type": "command_execution",
                  "command": "pwd", "aggregated_output": "/test", "exit_code": 0}}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Hi!"}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10,
                  "cached_input_tokens": 4, "output_tokens": 2}}))
open(out, "w").write("Hi!\\n")
"""


async def test_codex_reads_reply_file(tmp_path, monkeypatch):
    log = tmp_path / "argv.json"
    monkeypatch.setenv("ARGV_LOG", str(log))
    cfg = CodexCliAdapter(
        type="codex_cli",
        session_id="sess-2",
        profile="work",
        executable=fake_exe(tmp_path, CODEX_OK),
    )
    events = await collect(build_adapter(cfg), "the prompt")
    assert [e for e in events if not isinstance(e, CliEvent)] == [
        Delta("Hi!"),
        Final("Hi!", session_id="t"),
    ]
    cli = [e for e in events if isinstance(e, CliEvent)]
    command = next(e.data["item"] for e in cli if e.data.get("item", {}).get("command"))
    assert command["command"] == "pwd" and command["aggregated_output"] == "/test"
    completed = next(e for e in cli if e.data["type"] == "turn.completed")
    assert completed.usage == {
        "input_tokens": 10,
        "cache_read_input_tokens": 4,
        "output_tokens": 2,
    }
    seen = json.loads(log.read_text())
    assert seen["prompt"] == "the prompt"
    argv = seen["argv"]
    assert argv[:5] == ["exec", "-p", "work", "-s", "read-only"]
    assert argv[5] == "resume" and argv[-2:] == ["sess-2", "-"]
    assert "--json" in argv


@pytest.mark.parametrize("report_thread", [True, False])
async def test_codex_requires_thread_id_for_new_session(tmp_path, monkeypatch, report_thread):
    log = tmp_path / "argv.json"
    monkeypatch.setenv("ARGV_LOG", str(log))
    body = CODEX_OK if report_thread else CODEX_OK.replace('"thread.started"', '"other"')
    adapter = build_adapter(
        CodexCliAdapter(
            type="codex_cli", session_id="configured", executable=fake_exe(tmp_path, body)
        )
    )
    if report_thread:
        events = await collect_session(adapter, None)
        assert events[-1] == Final("Hi!", session_id="t")
        argv = json.loads(log.read_text())["argv"]
        assert "resume" not in argv and "configured" not in argv
        await collect_session(adapter, events[-1].session_id)
        assert json.loads(log.read_text())["argv"][-2:] == ["t", "-"]
    else:
        with pytest.raises(AdapterError, match="did not report"):
            await collect_session(adapter, None)
        argv = json.loads(log.read_text())["argv"]
        assert "resume" not in argv and "configured" not in argv


async def collect_session(adapter, session_id):
    return [event async for event in adapter.run_session("prompt", session_id)]


@pytest.mark.parametrize(
    ("body", "match"),
    [
        (
            'sys.stderr.write("Error: no rollout found for thread id x\\n"); sys.exit(1)',
            "no rollout found",
        ),
        (
            'print(json.dumps({"type": "turn.failed", "error": {"message": "quota exceeded"}}));'
            " sys.exit(1)",
            "quota exceeded",
        ),
        ("pass", "empty reply"),
    ],
)
async def test_codex_failures(tmp_path, body, match):
    cfg = CodexCliAdapter(type="codex_cli", session_id="s", executable=fake_exe(tmp_path, body))
    with pytest.raises(AdapterError, match=match):
        await collect(build_adapter(cfg))
