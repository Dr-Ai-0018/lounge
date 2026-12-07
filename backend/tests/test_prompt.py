import pytest

from lounge.config import LoungeConfig
from lounge.wake.prompt import MarkerFilter, build_prompt, parse_reactions, parse_reply


def test_prompt_uses_names_in_chat_and_reserves_mentions_for_direct_attention():
    config = LoungeConfig.model_validate(
        {
            "members": [
                {"id": "alex", "display_name": "Alex", "kind": "human"},
                {
                    "id": "willow",
                    "display_name": "Willow",
                    "kind": "agent",
                    "adapter": {"type": "command", "argv": ["true"]},
                },
            ],
        }
    )
    prompt = build_prompt(config, config.agents[0], [], None, None)
    assert "use names, nicknames, or family terms" in prompt
    assert "Use @name only when you need someone in particular to answer" in prompt
    assert "or have something just for them" in prompt
    assert "If you @mention one agent, only that agent wakes up." in prompt


@pytest.mark.parametrize(
    ("text", "body", "reactions"),
    [
        ("hi [[react:😂]]", "hi ", [(None, "😂")]),
        ("[[react:#42 ❤️]] done", " done", [(42, "❤️")]),
        ("[[react:😂]][[react:#7 ☕]]", "", [(None, "😂"), (7, "☕")]),
        ("[[react:💥]]", "", [(None, "💥")]),
        ("[[react:]] [[react:#bad 😂]]", " ", []),
        ("plain [[brackets]]", "plain [[brackets]]", []),
    ],
)
def test_parse_reactions(text, body, reactions):
    assert parse_reactions(text) == (body, reactions)
    assert parse_reply(text + "[[end]][[pass]]") == (body.strip(), True)


@pytest.mark.parametrize(
    "marker",
    ["[[react:😂]]", "[[react:#42 ❤️]]", "[[react:💥]]", "[[react:]]", "[[react:#bad 😂]]"],
)
def test_react_marker_hidden_at_every_chunk_boundary(marker):
    text = f"hello {marker} world [[end]]"
    for split in range(len(text) + 1):
        filtered = MarkerFilter()
        assert filtered.feed(text[:split]) + filtered.feed(text[split:]) == "hello  world "
    filtered = MarkerFilter()
    assert "".join(filtered.feed(char) for char in text) == "hello  world "


def test_marker_filter_releases_ordinary_and_overlong_brackets():
    filtered = MarkerFilter()
    assert filtered.feed("ordinary [[") == "ordinary "
    assert filtered.feed("word continues") == "[[word continues"
    overlong = "[[react:" + "x" * 40
    for chunks in ([overlong + "]] tail"], list(overlong + "]] tail")):
        filtered = MarkerFilter()
        assert "".join(filtered.feed(chunk) for chunk in chunks) == overlong + "]] tail"
    filtered = MarkerFilter()
    assert filtered.feed(overlong) == overlong
    assert parse_reactions(overlong + "]]") == ("", [(None, "x" * 40)])


def test_marker_filter_hides_complete_marker_at_buffer_limit():
    longest = "[[react:" + "x" * 30 + "]]"
    assert len(longest) == 40
    for chunks in ([longest], list(longest)):
        filtered = MarkerFilter()
        assert "".join(filtered.feed(chunk) for chunk in chunks) == ""
    assert parse_reactions(longest) == ("", [(None, "x" * 30)])


def test_oversized_message_id_is_stripped_and_treated_as_missing():
    assert parse_reactions("[[react:#" + "9" * 5000 + " 😂]]") == ("", [(0, "😂")])
