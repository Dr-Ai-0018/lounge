"""Persisted room-time draws for schedules with variable sleep or wake times."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from functools import partial
from hashlib import sha256
from secrets import randbelow

from ..store import Store
from .schedule import MINUTES_PER_DAY, DailySchedule, _boundary, _minute

ONE_DAY = timedelta(days=1)


def _draw(center: int, spread: int, earliest: int, latest: int) -> int:
    minute = center + (randbelow(2 * spread + 1) - spread if spread else 0)
    return max(earliest, min(minute, latest))


@dataclass(frozen=True)
class Morning:
    day: date
    slept_at: datetime
    woke_at: datetime


@dataclass(frozen=True)
class _Day:
    morning: datetime
    periods: tuple[tuple[datetime, datetime], ...]
    earliest: datetime | None
    cutoff: datetime | None


class JitteredSchedule(DailySchedule):
    def __init__(
        self,
        windows: list[str],
        bedtime: tuple[str, str] | None,
        drowsy: int,
        wake: int,
        zone: tzinfo,
    ) -> None:
        super().__init__(windows, bedtime)
        self._zone = zone
        self._drowsy = drowsy
        self._wake = wake
        self._ends: dict[int, list[int]] = {}
        for start, end in self._all_windows:
            minute = _minute(start)
            self._ends.setdefault(minute, []).append(
                minute + (_minute(end) - minute) % MINUTES_PER_DAY
            )
        self._starts = sorted(self._ends)
        self._bedtime_center = None
        if self.bedtime is not None:
            self._bedtime_center = (
                max(self._ends[self.bedtime.start]) if self._drowsy else self.bedtime.latest
            )
        self._days: dict[date, _Day] = {}
        self._prepared_for: date | None = None
        settings = (sorted(windows), bedtime, drowsy, wake, str(zone))
        self._key = sha256(repr(settings).encode()).hexdigest()[:24]

    async def prepare(self, store: Store, agent_id: str, day: date) -> None:
        if self._prepared_for == day:
            return
        # A shifted opening can cross midnight. Keep enough dates for overnight
        # windows and for the next opening even when it shifts to the following date.
        days: dict[date, _Day] = {}
        for offset in range(-2, 3):
            current = day + offset * ONE_DAY
            cached = self._days.get(current)
            if cached is None:
                key = f"schedule:{agent_id}:{self._key}:{current}"
                stamps = await store.get_or_create_state(key, partial(self._draw_day, current))
                cached = self._read_day(current, stamps)
            days[current] = cached
        self._days = days
        self._prepared_for = day

    def _draw_day(self, day: date) -> str:
        starts = self._starts
        previous = [starts[-1] - MINUTES_PER_DAY, *starts[:-1]]
        following = [*starts[1:], starts[0] + MINUTES_PER_DAY]
        times = []
        for before, start, after in zip(previous, starts, following, strict=True):
            # Keep distinct openings ordered and preserve at least one minute
            # of fixed windows. Bedtime also bounds the evening and morning.
            earliest = (before + start) // 2 + 1
            latest = min((start + after) // 2, min(self._ends[start]) - 1)
            if self.bedtime is not None:
                if start == starts[0]:
                    earliest = max(earliest, self.bedtime.latest - MINUTES_PER_DAY + 1)
                if start == self.bedtime.start:
                    latest = min((start + after) // 2, self.bedtime.earliest)
            minute = _draw(start, self._wake, earliest, latest)
            times.append(_boundary(day, minute, self._zone))
        if self.bedtime is not None:
            minute = self._bedtime_minute(self._drowsy)
            times.append(_boundary(day, minute, self._zone))
        return " ".join(stamp.isoformat() for stamp in times)

    def _bedtime_minute(self, spread: int) -> int:
        assert self.bedtime is not None and self._bedtime_center is not None
        return _draw(self._bedtime_center, spread, self.bedtime.earliest, self.bedtime.latest)

    def _read_day(self, day: date, stamps: str) -> _Day:
        starts = tuple(map(datetime.fromisoformat, stamps.split()))
        earliest = cutoff = None
        if self.bedtime is not None:
            earliest = _boundary(day, self.bedtime.earliest, self._zone)
            starts, cutoff = starts[:-1], starts[-1]
        periods = tuple(
            (
                start,
                cutoff
                if cutoff is not None and nominal == self._starts[-1]
                else _boundary(day, max(self._ends[nominal]), self._zone),
            )
            for nominal, start in zip(self._starts, starts, strict=True)
        )
        return _Day(starts[0], periods, earliest, cutoff)

    def _nightfall(self, day: _Day, chosen_at: datetime | None) -> datetime:
        assert day.earliest is not None and day.cutoff is not None
        if chosen_at is not None:
            chosen = chosen_at.astimezone(UTC)
            if day.earliest <= chosen < day.cutoff:
                return chosen
        return day.cutoff

    def _periods(self) -> Iterator[tuple[datetime, datetime]]:
        for day in self._days.values():
            yield from day.periods

    def can_sleep(self, now: datetime) -> bool:
        stamp = now.astimezone(UTC)
        return any(
            day.earliest <= stamp < day.cutoff
            for day in self._days.values()
            if day.earliest is not None and day.cutoff is not None
        )

    def drowsy(self, now: datetime) -> bool:
        stamp = now.astimezone(UTC)
        return bool(self._drowsy) and any(
            timedelta(0) < day.cutoff - stamp <= timedelta(minutes=30)
            for day in self._days.values()
            if day.cutoff is not None
        )

    def asleep_at(self, now: datetime, chosen_at: datetime | None = None) -> datetime | None:
        if self.bedtime is not None:
            stamp = now.astimezone(UTC)
            for date_, day in self._days.items():
                tomorrow = self._days.get(date_ + ONE_DAY)
                since = self._nightfall(day, chosen_at)
                if tomorrow is not None and since <= stamp < tomorrow.morning:
                    return since.astimezone(now.tzinfo)
        return None

    def online(self, now: datetime, chosen_at: datetime | None = None) -> bool:
        stamp = now.astimezone(UTC)
        return self.asleep_at(now, chosen_at) is None and any(
            start <= stamp < end for start, end in self._periods()
        )

    def next_online(self, now: datetime, chosen_at: datetime | None = None) -> datetime:
        stamp = now.astimezone(UTC)
        for start in sorted({start for start, _ in self._periods() if start > stamp}):
            if self.online(start, chosen_at):
                return start.astimezone(now.tzinfo)
        raise ValueError("no future online window in the prepared schedule")

    def next_rest(self, now: datetime) -> datetime | None:
        stamp = now.astimezone(UTC)
        periods = sorted(
            (start, end, date_, day.cutoff is not None and index == len(day.periods) - 1)
            for date_, day in self._days.items()
            for index, (start, end) in enumerate(day.periods)
        )
        rest = stamp
        for start, end, date_, evening in periods:
            if start > rest:
                return rest.astimezone(now.tzinfo) if rest > stamp else None
            if end <= stamp:
                continue
            if evening:
                return _boundary(date_, self._bedtime_minute(0), self._zone).astimezone(now.tzinfo)
            rest = max(rest, end)
        # The last prepared interval has no known gap after it.
        return None

    def morning(self, now: datetime, chosen_at: datetime | None) -> Morning | None:
        stamp = now.astimezone(UTC)
        for date_, day in reversed(self._days.items()):
            wake = day.morning
            if stamp < wake:
                continue
            yesterday = self._days.get(date_ - ONE_DAY)
            if yesterday is None or (day.earliest is not None and stamp >= day.earliest):
                return None
            end = wake
            for start, until in sorted(self._periods()):
                if start > end:
                    break
                end = max(end, until)
            if stamp >= end:
                return None
            if self.bedtime is not None:
                slept = self._nightfall(yesterday, chosen_at)
            else:
                slept = min(wake, max(end for start, end in self._periods() if start < wake))
            return Morning(date_, slept, wake)
        return None
