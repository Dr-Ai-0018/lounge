"""Daily windows are expressed in room wall time."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

MINUTES_PER_DAY = 24 * 60


def _minute(clock: time) -> int:
    return clock.hour * 60 + clock.minute


def _boundary(day: date, minute: int, zone: tzinfo) -> datetime:
    wall = datetime.combine(day, time.min) + timedelta(minutes=minute)
    # Use the first occurrence on a repeated hour, or the first valid minute
    # after a skipped boundary.
    while True:
        stamp = wall.replace(tzinfo=zone).astimezone(UTC)
        if stamp.astimezone(zone).replace(tzinfo=None) == wall:
            return stamp
        wall += timedelta(minutes=1)


@dataclass(frozen=True)
class Morning:
    day: date
    slept_at: datetime
    woke_at: datetime


@dataclass(frozen=True)
class Bedtime:
    start: int
    earliest: int
    latest: int
    wake: int

    @classmethod
    def from_times(cls, starts: list[time], bedtime: tuple[str, str]) -> "Bedtime":
        final = max(map(_minute, starts))
        earliest, latest = (
            final + (_minute(time.fromisoformat(clock)) - final) % MINUTES_PER_DAY
            for clock in bedtime
        )
        wake = final + min(
            (_minute(clock) - final) % MINUTES_PER_DAY or MINUTES_PER_DAY for clock in starts
        )
        if not final <= earliest < latest < wake:
            raise ValueError("bedtime must fall between the last online start and the next start")
        return cls(final, earliest, latest, wake)

    def boundaries(self, now: datetime) -> tuple[datetime, datetime, datetime, datetime]:
        zone = now.tzinfo
        assert zone is not None
        day = now.date()
        if now.astimezone(UTC) < _boundary(day, self.start, zone):
            day -= timedelta(days=1)
        return (
            _boundary(day, self.start, zone),
            _boundary(day, self.earliest, zone),
            _boundary(day, self.latest, zone),
            _boundary(day, self.wake, zone),
        )


class DailySchedule:
    def __init__(self, windows: list[str], bedtime: tuple[str, str] | None = None) -> None:
        self._all_windows = [
            (time.fromisoformat(window[:5]), time.fromisoformat(window[6:])) for window in windows
        ]
        self.bedtime = (
            Bedtime.from_times([start for start, _ in self._all_windows], bedtime)
            if bedtime
            else None
        )
        self.windows = [
            (start, end)
            for start, end in self._all_windows
            if self.bedtime is None or _minute(start) != self.bedtime.start
        ]

    def can_sleep(self, now: datetime) -> bool:
        if self.bedtime is None:
            return False
        _, earliest, latest, _ = self.bedtime.boundaries(now)
        return earliest <= now.astimezone(UTC) < latest

    def asleep_at(self, now: datetime, chosen_at: datetime | None = None) -> datetime | None:
        if self.bedtime is None:
            return None
        _, earliest, latest, wake = self.bedtime.boundaries(now)
        stamp = now.astimezone(UTC)
        since = latest
        if chosen_at is not None and earliest <= chosen_at.astimezone(UTC) < latest:
            since = chosen_at.astimezone(UTC)
        return since.astimezone(now.tzinfo) if since <= stamp < wake else None

    def online(self, now: datetime, chosen_at: datetime | None = None) -> bool:
        if self.bedtime is not None:
            start, _, _, wake = self.bedtime.boundaries(now)
            if start <= now.astimezone(UTC) < wake:
                return self.asleep_at(now, chosen_at) is None
        local = now.time()
        return any(
            start <= local < end if start < end else local >= start or local < end
            for start, end in self.windows
        )

    def next_online(self, now: datetime, chosen_at: datetime | None = None) -> datetime:
        # Step over real minutes so skipped and repeated wall times follow the same
        # rules here as they do for live wake-ups.
        minute = now.astimezone(UTC).replace(second=0, microsecond=0) + timedelta(minutes=1)
        if self.bedtime is not None and self.asleep_at(now, chosen_at) is not None:
            _, _, _, minute = self.bedtime.boundaries(now)
        while True:
            local = minute.astimezone(now.tzinfo)
            if self.online(local, chosen_at):
                return local
            minute += timedelta(minutes=1)

    def next_rest(self, now: datetime) -> datetime | None:
        """Return the end of the current online period, using the usual bedtime."""
        # Check real minutes as in next_online. Two days cover a daily cycle
        # across a clock change and bound the search for a continuously online member.
        minute = now.astimezone(UTC).replace(second=0, microsecond=0)
        for offset in range(1, 2 * MINUTES_PER_DAY + 1):
            local = (minute + timedelta(minutes=offset)).astimezone(now.tzinfo)
            if not self.online(local):
                return local
        return None

    def morning(self, now: datetime, chosen_at: datetime | None) -> Morning | None:
        zone = now.tzinfo
        assert zone is not None
        day = now.date()
        previous = day - timedelta(days=1)
        periods = sorted(
            (
                _boundary(day, _minute(start), zone),
                _boundary(day, _minute(end) + (MINUTES_PER_DAY if end < start else 0), zone),
            )
            for start, end in self._all_windows
        )
        wake = periods[0][0]
        stamp = now.astimezone(UTC)
        if stamp < wake:
            return None
        end = wake
        for start, until in periods:
            if start > end:
                break
            end = max(end, until)
        if self.bedtime is not None:
            start = _boundary(day, self.bedtime.start, zone)
            earliest = _boundary(day, self.bedtime.earliest, zone)
            if stamp >= earliest:
                return None
            if start <= end:
                end = max(end, earliest)
        if stamp >= end:
            return None
        before_wake = (wake - timedelta(microseconds=1)).astimezone(zone)
        slept = self.asleep_at(before_wake, chosen_at)
        if slept is None:
            slept = min(
                wake,
                max(
                    _boundary(
                        previous, _minute(end) + (MINUTES_PER_DAY if end < start else 0), zone
                    )
                    for start, end in self._all_windows
                ),
            )
        return Morning(day, slept.astimezone(UTC), wake)
