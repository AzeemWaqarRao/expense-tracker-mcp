"""Date parsing and calendar-month ranges.

Payday is the 1st, so every reporting period is a plain calendar month.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

_RELATIVE = re.compile(r"^-(\d+)\s*d$")

PERIODS = ("this_month", "last_month", "ytd", "all")


def today() -> date:
    return date.today()


def parse_date(value: str | date | None, ref: date | None = None) -> date:
    """Parse agent-supplied dates leniently. `None` means today."""
    ref = ref or today()
    if value is None:
        return ref
    if isinstance(value, date):
        return value

    text = str(value).strip().lower()
    if text in ("", "today", "now"):
        return ref
    if text == "yesterday":
        return ref - timedelta(days=1)

    relative = _RELATIVE.match(text)
    if relative:
        return ref - timedelta(days=int(relative.group(1)))

    try:
        return date.fromisoformat(text)
    except ValueError:
        pass

    # A bare day number means the most recent occurrence of that day, so "28"
    # on the 3rd of the month resolves backwards instead of into the future.
    if text.isdigit() and 1 <= int(text) <= 31:
        return _most_recent_day(int(text), ref)

    raise ValueError(
        f"Could not parse date {value!r}. Use YYYY-MM-DD, 'today', 'yesterday', "
        "'-3d', or a day number like '28'."
    )


def _most_recent_day(day: int, ref: date) -> date:
    if day <= ref.day:
        return ref.replace(day=day)
    year, month = (ref.year, ref.month - 1) if ref.month > 1 else (ref.year - 1, 12)
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def month_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def parse_month(value: str | None, ref: date | None = None) -> tuple[int, int]:
    """Parse 'YYYY-MM'. `None` means the current month."""
    ref = ref or today()
    if value is None:
        return ref.year, ref.month
    try:
        year, month = str(value).strip().split("-")[:2]
        year, month = int(year), int(month)
        if not 1 <= month <= 12:
            raise ValueError
    except ValueError:
        raise ValueError(f"Could not parse month {value!r}. Use 'YYYY-MM', e.g. '2026-07'.")
    return year, month


def period_range(period: str, ref: date | None = None) -> tuple[date, date]:
    ref = ref or today()
    period = (period or "this_month").strip().lower()

    if period == "this_month":
        return month_bounds(ref.year, ref.month)
    if period == "last_month":
        year, month = (ref.year, ref.month - 1) if ref.month > 1 else (ref.year - 1, 12)
        return month_bounds(year, month)
    if period == "ytd":
        return date(ref.year, 1, 1), ref
    if period == "all":
        return date(1970, 1, 1), date(2999, 12, 31)

    raise ValueError(f"Unknown period {period!r}. Use one of: {', '.join(PERIODS)}.")


def days_left_in_month(ref: date | None = None) -> int:
    ref = ref or today()
    return calendar.monthrange(ref.year, ref.month)[1] - ref.day
