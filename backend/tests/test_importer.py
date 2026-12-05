import asyncio
import json

import pytest

from lounge.cli import main
from lounge.config import load_config
from lounge.store import Store

CONFIG = """
[server]
data_dir = "data"
[[members]]
id = "alex"
display_name = "Alex"
kind = "human"
[[members]]
id = "willow"
display_name = "Willow"
kind = "agent"
[members.adapter]
type = "command"
argv = ["true"]
"""


@pytest.fixture
def cfg_path(tmp_path):
    p = tmp_path / "lounge.toml"
    p.write_text(CONFIG)
    return p


def test_import_appends_in_order_with_timestamps(tmp_path, cfg_path, capsys):
    src = tmp_path / "old.jsonl"
    src.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "author": "willow",
                        "body": "早上好",
                        "created_at": "2026-10-24T08:00:00+08:00",
                    }
                ),
                "",
                json.dumps({"author": "alex", "body": " hi "}),
            ]
        )
    )
    assert main(["--config", str(cfg_path), "import", str(src)]) == 0
    assert "imported 2" in capsys.readouterr().out
    store = Store(load_config(cfg_path).server.data_dir)
    msgs = asyncio.run(store.messages_after(0))
    store.close()
    assert [(m.author, m.body) for m in msgs] == [("willow", "早上好"), ("alex", "hi")]
    assert msgs[0].created_at == "2026-10-24T00:00:00.000+00:00"
    assert all(m.to_dict()["meta"] == {"imported": True} for m in msgs)


@pytest.mark.parametrize(
    ("line", "fragment"),
    [
        ('{"author": "nobody", "body": "x"}', "not a configured member"),
        ('{"author": "alex", "body": ""}', "non-empty"),
        ('{"author": "alex", "body": "x", "created_at": "yesterday"}', "ISO 8601"),
        ('{"author": "alex", "body": "x", "created_at": "2026-01-01T00:00:00"}', "timezone"),
        ("[1]", "expected an object"),
        ("{oops", "not valid JSON"),
    ],
)
def test_bad_lines_write_nothing(tmp_path, cfg_path, capsys, line, fragment):
    src = tmp_path / "bad.jsonl"
    src.write_text('{"author": "alex", "body": "fine"}\n' + line + "\n")
    assert main(["--config", str(cfg_path), "import", str(src)]) == 1
    assert fragment in capsys.readouterr().err
    assert not (tmp_path / "data").exists()
