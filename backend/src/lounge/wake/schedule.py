"""Daily windows are expressed in room wall time."""

from datetime import UTC, datetime, time, timedelta


class DailySchedule:
    def __init__(self, windows: list[str]) -> None:
        self.windows = [
            (time.fromisoformat(window[:5]), time.fromisoformat(window[6:])) for window in windows
        ]

    def online(self, now: datetime) -> bool:
        local = now.time()
        return any(
            start <= local < end if start < end else local >= start or local < end
            for start, end in self.windows
        )

    def next_online(self, now: datetime) -> datetime:
        # Step over real minutes so skipped and repeated wall times follow the same
        # rules here as they do for live wake-ups.
        minute = now.astimezone(UTC).replace(second=0, microsecond=0)
        while True:
            minute += timedelta(minutes=1)
            local = minute.astimezone(now.tzinfo)
            if self.online(local):
                return local
