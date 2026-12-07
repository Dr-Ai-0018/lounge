from pathlib import Path

import pytest

from lounge.config import ConfigError, load_config

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "configs" / "example.toml"

HUMAN = '[[members]]\nid = "h"\ndisplay_name = "H"\nkind = "human"\n'


def write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "lounge.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_example_config_is_valid():
    cfg = load_config(EXAMPLE)
    assert cfg.human.id == "alex"
    assert [a.id for a in cfg.agents] == ["willow", "rowan"]
    assert cfg.server.data_dir == (REPO / "data").resolve()
    assert cfg.member("willow").persona_file == REPO / "configs" / "personas" / "willow.md"


def test_missing_file_is_reported(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")


def test_env_var_is_required_without_path(monkeypatch):
    monkeypatch.delenv("LOUNGE_CONFIG", raising=False)
    with pytest.raises(ConfigError, match="LOUNGE_CONFIG"):
        load_config()


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (HUMAN + HUMAN.replace('"h"', '"h2"', 1), "exactly one human"),
        (HUMAN + HUMAN, "duplicate member ids: h"),
        (HUMAN + '[[members]]\nid = "a"\ndisplay_name = "A"\nkind = "agent"\n', "needs an"),
        (
            HUMAN + '[[members]]\nid = "Bad Id"\ndisplay_name = "B"\nkind = "human"\n',
            "members.1.id",
        ),
        ('[limits]\ntimezone = "Mars/Base"\n' + HUMAN, "limits.timezone"),
        ("[server]\nprot = 1\n" + HUMAN, "server.prot"),
        (
            HUMAN
            + '[[members]]\nid = "a"\ndisplay_name = "A"\nkind = "agent"\n'
            + '[members.adapter]\ntype = "claude_cli"\nsession_id = "x"\nmax_budget_usd = 0\n',
            "max_budget_usd",
        ),
    ],
)
def test_invalid_configs_point_at_the_field(tmp_path, body, fragment):
    with pytest.raises(ConfigError) as info:
        load_config(write(tmp_path, body))
    assert fragment in str(info.value)


def test_invalid_toml(tmp_path):
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(write(tmp_path, "[[members]\n"))


@pytest.mark.parametrize("value", ["[-1, 2]", "[3, 2]", "[1]", "[0, inf]", "[nan, 2]", "[true, 2]"])
def test_invalid_wake_delay_points_at_the_field(tmp_path, value):
    with pytest.raises(ConfigError, match=r"limits.wake_delay_seconds"):
        load_config(write(tmp_path, f"[limits]\nwake_delay_seconds = {value}\n" + HUMAN))


@pytest.mark.parametrize(("value", "expected"), [("[0, 0]", (0, 0)), ("[0.5, 2]", (0.5, 2))])
def test_wake_delay_accepts_zero_and_fractional_seconds(tmp_path, value, expected):
    config = load_config(write(tmp_path, f"[limits]\nwake_delay_seconds = {value}\n" + HUMAN))
    assert config.limits.wake_delay_seconds == expected


def test_room_defaults_and_custom_values(tmp_path):
    defaults = load_config(write(tmp_path, HUMAN)).room
    assert defaults.name == "Lounge"
    assert defaults.reactions == ["❤️", "😂", "👍", "🥺", "🌙", "☕"]
    room = load_config(write(tmp_path, '[room]\nname = "客厅"\nreactions = ["☕"]\n' + HUMAN)).room
    assert room.name == "客厅"
    assert room.reactions == ["☕"]


@pytest.mark.parametrize(
    "value",
    ["[]", '["😂", "😂"]', '[""]', '["  "]', "[42]", '"😂"', str(["a"] * 13)],
)
def test_invalid_room_reactions_raise_config_error(tmp_path, value):
    with pytest.raises(ConfigError, match=r"room.reactions"):
        load_config(write(tmp_path, f"[room]\nreactions = {value}\n" + HUMAN))


def test_twelve_distinct_room_reactions_are_valid(tmp_path):
    values = [str(i) for i in range(12)]
    assert (
        load_config(write(tmp_path, f"[room]\nreactions = {values!r}\n" + HUMAN)).room.reactions
        == values
    )
