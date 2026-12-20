"""Reporting periods: calendar months, UK tax years (6 April to 5 April), years, ranges."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

UK_TZ = "Europe/London"


@dataclass(frozen=True)
class Period:
    label: str
    first_day: date        # inclusive
    last_day: date         # inclusive
    tz: str = "UTC"

    @property
    def start(self) -> datetime:
        """First instant, in UTC."""
        return datetime.combine(self.first_day, time(), ZoneInfo(self.tz)).astimezone(UTC)

    @property
    def end(self) -> datetime:
        """First instant after the period, in UTC (exclusive bound)."""
        nxt = self.last_day + timedelta(days=1)
        return datetime.combine(nxt, time(), ZoneInfo(self.tz)).astimezone(UTC)

    def contains(self, ts: datetime) -> bool:
        return self.start <= ts < self.end


def month(spec: str, tz: str = "UTC") -> Period:
    """``"2026-11"`` → 1-30 November 2026."""
    m = re.fullmatch(r"(\d{4})-(\d{2})", spec.strip())
    if not m or not 1 <= int(m.group(2)) <= 12:
        raise ValueError(f"month must look like 2026-11, got {spec!r}")
    y, mo = int(m.group(1)), int(m.group(2))
    first = date(y, mo, 1)
    last = (date(y + (mo == 12), mo % 12 + 1, 1)) - timedelta(days=1)
    return Period(f"{y:04d}-{mo:02d}", first, last, tz)


def uk_tax_year(spec: str | int) -> Period:
    """``"2026-27"``, ``"2026/27"`` or ``2026`` → 6 April 2026 to 5 April 2027 (UK time)."""
    text = str(spec).strip()
    m = re.fullmatch(r"(\d{4})(?:[-/](\d{2}|\d{4}))?", text)
    if not m:
        raise ValueError(f"UK tax year must look like 2026-27, got {spec!r}")
    y = int(m.group(1))
    if m.group(2):
        tail = int(m.group(2)) % 100
        if tail != (y + 1) % 100:
            raise ValueError(f"{text}: the second year must follow the first (e.g. {y}-{(y + 1) % 100:02d})")
    return Period(f"{y}-{(y + 1) % 100:02d}", date(y, 4, 6), date(y + 1, 4, 5), UK_TZ)


def calendar_year(year: int, tz: str = "UTC") -> Period:
    return Period(str(year), date(year, 1, 1), date(year, 12, 31), tz)


def date_range(first: date, last: date, tz: str = "UTC") -> Period:
    if last < first:
        raise ValueError("the end date is before the start date")
    return Period(f"{first.isoformat()}..{last.isoformat()}", first, last, tz)


def uk_tax_year_of(d: date) -> Period:
    return uk_tax_year(d.year if d >= date(d.year, 4, 6) else d.year - 1)


def months_between(first: date, last: date, tz: str = "UTC") -> list[Period]:
    """Every calendar month touching ``first``..``last``, oldest first."""
    out: list[Period] = []
    y, mo = first.year, first.month
    while (y, mo) <= (last.year, last.month):
        out.append(month(f"{y:04d}-{mo:02d}", tz))
        y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    return out
