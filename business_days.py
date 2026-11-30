"""The ONE business-day calendar for the whole build.

WHY THIS MODULE EXISTS
----------------------
Before this module the repository carried five near-duplicate business-day
implementations across four modules, under TWO incompatible inclusion
conventions:

    client_pulse._working_days_in_range        count days in a range
    exec_summary._working_days_in_range        (identical copy)
    qa_production._working_days_in_range       (identical copy)
    capacity_calendar_year.working_days_in_range (identical copy)

    capacity_needed._bdays_back                window start, END-INCLUSIVE
    goal_remediation._bdays_back               window start, END-INCLUSIVE
    client_pulse._seven_biz_days_back          window start, END-EXCLUSIVE
    client_pulse._pulse_capacity_summary       window start, END-EXCLUSIVE
                                               (inline, uncalled by anything)

The two `_bdays_back` conventions did not merely differ in style — they
produced different windows. The end-exclusive form counts `n` business days
STRICTLY BEFORE the anchor and then hands the caller a window that also
contains the anchor, so a window labelled "trailing 7 business days" held
EIGHT business dates whenever the anchor was a weekday, and seven whenever it
happened to fall on a weekend. A window whose size depends on which day of the
week the build runs is not a window; it is a silent per-run rescale of every
rate computed over it (Client Pulse DOH throughput, the Pulse capacity
run-rate). Findings N-A1 / N-A2.

THE CONVENTION, stated once
---------------------------
`business_days_back(end, n)` returns the FIRST date of the trailing window of
`n` business days ENDING ON AND INCLUDING `end`. Therefore, for every `n >= 1`
and every anchor — weekday or weekend:

    business_days_in_range(business_days_back(end, n), end) == n

That identity is the whole contract. It holds on a weekend anchor because a
weekend `end` contributes nothing to the count, so the walk simply reaches
further back. `capacity_needed._bdays_back` already had this convention; it is
the one kept.

NO HOLIDAY CALENDAR. Business day means Mon-Fri, full stop. No holiday
calendar is approved anywhere in the model, and inventing one here would put
this basis out of step with every existing caller for no governed reason
(the same reasoning `capacity_calendar_year.working_days_in_range` carried).

This module imports nothing from the repository, so any module may use it
without creating a cycle.
"""
from __future__ import annotations

from datetime import date, timedelta

#: Monday..Friday. `date.weekday()` is 0=Mon .. 6=Sun.
_LAST_BUSINESS_WEEKDAY = 4


def is_business_day(day: date) -> bool:
    """True when `day` is Mon-Fri."""
    return day.weekday() <= _LAST_BUSINESS_WEEKDAY


def business_days_in_range(start: date, end_inclusive: date) -> int:
    """Count Mon-Fri days from `start` through `end_inclusive`, both ends
    inclusive. Returns 0 when the range is empty (end before start)."""
    if end_inclusive < start:
        return 0
    n = 0
    d = start
    while d <= end_inclusive:
        if is_business_day(d):
            n += 1
        d += timedelta(days=1)
    return n


def business_dates_in_range(start: date, end_inclusive: date) -> list[date]:
    """Every Mon-Fri date from `start` through `end_inclusive`, ascending.

    `len(business_dates_in_range(a, b)) == business_days_in_range(a, b)` by
    construction — one enumeration, so a caller that needs the dates and a
    caller that needs the count can never disagree about the window."""
    if end_inclusive < start:
        return []
    out: list[date] = []
    d = start
    while d <= end_inclusive:
        if is_business_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def business_days_back(end: date, n: int) -> date:
    """First date of the trailing window of `n` business days ENDING ON AND
    INCLUDING `end`.

    The window `[business_days_back(end, n), end]` contains exactly `n`
    business dates for every anchor, weekday or weekend — see the module
    docstring. `end` itself counts toward `n` when it is a business day.

    Raises ValueError for `n < 1`: a trailing window of zero business days has
    no start date, and returning `end` for it would silently produce a
    one-business-day window instead.
    """
    if n < 1:
        raise ValueError(
            f"business_days_back(n={n!r}): a trailing business-day window must "
            f"contain at least one business day")
    cur = end
    seen = 1 if is_business_day(cur) else 0
    while seen < n:
        cur -= timedelta(days=1)
        if is_business_day(cur):
            seen += 1
    return cur


def trailing_business_window(end: date, n: int) -> tuple[date, date]:
    """`(start, end)` of the trailing window of `n` business days ending on
    and including `end`. Convenience over `business_days_back` for callers
    that pass both bounds around."""
    return business_days_back(end, n), end
