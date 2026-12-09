import pytest

from lounge.config import LoungeConfig
from lounge.store import Message
from lounge.wake.prompt import (
    MarkerFilter,
    build_prompt,
    parse_look,
    parse_reactions,
    parse_reply,
    parse_reply_target,
    parse_status,
)


def test_prompt_reads_like_a_notification_not_a_role_brief():
    config = LoungeConfig.model_validate(
        {
            "limits": {"timezone": "Asia/Shanghai"},
            "members": [
                {"id": "alex", "display_name": "Alex", "kind": "human", "nicknames": ["Al"]},
                {
                    "id": "willow",
                    "display_name": "Willow",
                    "kind": "agent",
                    "nicknames": ["Wil"],
                    "adapter": {"type": "command", "argv": ["true"]},
                },
                {
                    "id": "rowan",
                    "display_name": "Rowan",
                    "kind": "agent",
                    "adapter": {"type": "command", "argv": ["true"]},
                },
            ],
        }
    )
    message = Message(
        id=7,
        author="alex",
        body="hi",
        reply_to=None,
        created_at="2026-12-07T14:46:07.597+00:00",
        meta={},
    )
    prompt = build_prompt(config, config.agents[0], [message], None, None)
    assert "Here with you: Alex (Al), Rowan." in prompt
    assert "You're Willow. Just be yourself." in prompt
    assert "each line you write goes out as its own message" in prompt
    assert prompt.count("[[reply:#42]]") == 1
    assert "我现在的状态：未设置。 [[status:…]]" in prompt
    assert "@Rowan wakes only Rowan." in prompt
    assert "@alex" not in prompt and "@willow" not in prompt
    assert prompt.endswith("[#7 2026-12-07 22:46 Alex]\nhi\n")
    with_persona = build_prompt(config, config.agents[0], [message], "我就是我", None)
    assert "我就是我" in with_persona and "Just be yourself" not in with_persona
    continuing = build_prompt(
        config, config.agents[0], [message], None, None, continuing=True, status="散步"
    )
    assert "我现在的状态：「散步」。" in continuing
    assert "[[status:" not in continuing


def test_status_strips_markers_and_truncates_the_last_update():
    long_status = "字" * 60
    text = f"hi[[status:旧状态]] [[status:{long_status}]]there"
    assert parse_status(text) == ("hi there", "字" * 20)
    assert parse_status("[[status:旧状态]][[status:]]") == ("", "")
    assert parse_status("[[status: 第一行\n第二行 ]]") == ("", "第一行 第二行")
    assert parse_status("hi") == ("hi", None)
    filtered = MarkerFilter()
    assert "".join(filtered.feed(char) for char in text) == "hi there"
    assert not MarkerFilter().feed(f"[[status:{long_status}]]")
    embedded = "[[status:在看 [[look:#42]]"
    assert parse_look(embedded) == (embedded, None)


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


def test_sleep_marker_is_silent_when_streamed_and_removed_from_reply():
    filtered = MarkerFilter()
    assert "".join(filtered.feed(char) for char in "[[sleep]]") == ""
    assert parse_reply("晚安 [[sleep]]") == ("晚安", False)


def test_marker_filter_hides_complete_marker_at_buffer_limit():
    longest = "[[react:" + "x" * 30 + "]]"
    assert len(longest) == 40
    for chunks in ([longest], list(longest)):
        filtered = MarkerFilter()
        assert "".join(filtered.feed(chunk) for chunk in chunks) == ""
    assert parse_reactions(longest) == ("", [(None, "x" * 30)])


def test_oversized_message_id_is_stripped_and_treated_as_missing():
    assert parse_reactions("[[react:#" + "9" * 5000 + " 😂]]") == ("", [(0, "😂")])


def test_reply_marker_is_silent_when_streamed_and_rejects_out_of_range_ids():
    marker = "[[reply:#42]]"
    for split in range(len(marker) + 1):
        filtered = MarkerFilter()
        assert filtered.feed(marker[:split]) + filtered.feed(marker[split:]) == ""
    assert parse_reply_target(f"{marker} quoted [[reply:#43]]") == ("quoted", 42)
    assert parse_reply_target(f"[[reply:#{2**63}]] unquoted") == ("unquoted", None)
