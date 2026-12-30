"""Calendar boundaries for the dashboard's half-open Unix time ranges."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import ceil, floor
from zoneinfo import ZoneInfo

from fastapi import HTTPException

# Reserve a day for positive UTC offsets at the end of the datetime range.
MAX_EPOCH = 253402214400


@dataclass(frozen=True)
class Dates:
    start: float
    end: float
    zone: ZoneInfo

    def day(self, timestamp: float) -> date:
        # A local day starts on a whole second. Rounding could move a time to the next day.
        return datetime.fromtimestamp(floor(timestamp), self.zone).date()

    def days(self) -> Iterator[date]:
        current = self.day(self.start)
        # Use the preceding second for an exclusive midnight, avoiding datetime rounding.
        last = self.day(ceil(self.end) - 1)
        while current <= last:
            yield current
            current += timedelta(days=1)


def dates(start: float | None, end: float | None, timezone: str | None) -> Dates | None:
    if start is None and end is None and timezone is None:
        return None  # Older API clients request the original all-history feed.
    if start is None or end is None or not 0 <= start < end < MAX_EPOCH:
        raise HTTPException(422, "Provide a valid start and later end in Unix seconds")
    try:
        zone = ZoneInfo(timezone or "")
    except (KeyError, ValueError, IsADirectoryError) as exc:
        raise HTTPException(422, "Provide an IANA time zone such as America/Denver") from exc
    return Dates(start, end, zone)


def bucket(day: date, period: str) -> str:
    if period == "month":
        return day.strftime("%Y-%m")
    if period == "week":
        year, week, _ = day.isocalendar()
        return f"{year}-W{week:02d}"
    return day.isoformat()
