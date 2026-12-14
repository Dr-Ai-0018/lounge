"""Parse private reminders and format initiative notifications."""

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from .schedule import Morning, _boundary

LATER_PREFIX = "[[later:"
LATER_HELP = (
    "我可以用 [[later:HH:MM 事情]] 或 [[later:10分钟后 事情]] 约自己再想起一件事"
    "（也支持 N小时后，每件最多 60 字，同时最多 5 件）。"
)
MORNING_HELP = "有作息时，[[later:明早 事情]] 会放进我下次起床时的通知。"
_MARKER = re.compile(r"\[\[later:(.*?)\]\]", re.DOTALL)
_REQUEST = re.compile(
    r"([01][0-9]:[0-5][0-9]|2[0-3]:[0-5][0-9]|明早|"
    r"[0-9]{1,10}(?:分钟|小时)后)\s+(.+)",
    re.DOTALL,
)
_DATE = re.compile(r"(?<![0-9])[0-9]{4}-[0-9]{2}-[0-9]{2}(?![0-9])")
MAX_PENDING_LATER = 5
MAX_LATER_CHARS = 60


@dataclass(frozen=True)
class Later:
    due_at: datetime
    morning_only: bool
    topic: str


@dataclass(frozen=True)
class Reminder(Later):
    id: int


def parse_later(text: str, now: datetime, *, has_schedule: bool) -> tuple[str, list[Later]]:
    reminders: list[Later] = []

    def collect(marker: re.Match[str]) -> str:
        match = _REQUEST.fullmatch(marker[1].strip())
        if match is None:
            return ""
        when, topic = match.groups()
        topic = " ".join(topic.split())
        if 0 < len(topic) <= MAX_LATER_CHARS and len(reminders) < MAX_PENDING_LATER:
            due_at = _due_at(when, now)
            if due_at is not None and (when != "明早" or has_schedule):
                reminders.append(Later(due_at, when == "明早", topic))
        return ""

    return _MARKER.sub(collect, text).strip(), reminders


def _due_at(when: str, now: datetime) -> datetime | None:
    stamp = now.astimezone(UTC)
    try:
        if when == "明早":
            # Only openings strictly after the reminder was set can deliver it.
            return stamp
        if ":" in when:
            hour, minute = map(int, when.split(":"))
            assert now.tzinfo is not None
            wall_minute = hour * 60 + minute
            due = _boundary(now.date(), wall_minute, now.tzinfo)
            return (
                due
                if due >= stamp
                else _boundary(now.date() + timedelta(days=1), wall_minute, now.tzinfo)
            )
        count = int(when[:-3])
        minutes = count * (60 if when.endswith("小时后") else 1)
        return stamp + timedelta(minutes=minutes) if minutes > 0 else None
    except OverflowError:
        return None


@dataclass(frozen=True)
class Initiative:
    morning: Morning | None = None
    reminders: tuple[Reminder, ...] = ()
    drift: bool = False

    def notice(
        self, today: date, overnight_count: int | None, threads: str, *, in_memory: bool
    ) -> str:
        lines: list[str] = []
        if self.morning is not None:
            overnight = f"攒了 {overnight_count} 条消息" if overnight_count else "没有新消息"
            lines.append(f"刚醒，夜里{overnight}。")
            if threads.strip():
                if in_memory:
                    lines.append("我可以看看小本本里还没聊完的事。")
                elif due := _due_threads(threads, today):
                    lines.extend(("我记着这些到期或快到期的事：", *due))
        lines.extend(f"我之前想着：{reminder.topic}" for reminder in self.reminders)
        if self.drift and self.morning is None:
            lines.append(
                "没人叫我，我自己醒了一会儿。想做点什么、找人聊聊，或者看一眼接着歇着，都由我。"
            )
        return "\n".join(lines)


def drift_gap_minutes(agent_id: str, since: datetime, bounds: tuple[int, int]) -> int:
    """A random-looking gap that stays the same for the same last wake, across restarts."""
    low, high = bounds
    digest = hashlib.sha256(f"{agent_id}|{since.isoformat()}".encode()).digest()
    return low + int.from_bytes(digest[:8]) % (high - low + 1)


def _due_threads(threads: str, today: date) -> list[str]:
    due = []
    for line in threads.splitlines():
        if match := _DATE.search(line):
            try:
                deadline = date.fromisoformat(match[0])
            except ValueError:
                continue
            if deadline <= today + timedelta(days=1):
                due.append(line.strip())
    return due
