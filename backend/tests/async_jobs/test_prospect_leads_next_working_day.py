"""Technical tests: prospect_leads works Monday to Friday; the next batch skips Saturday and Sunday."""

from datetime import date

import pytest

from app.async_jobs.prospect_leads import _is_working_day, _next_working_day


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (date(2026, 12, 7), date(2026, 12, 8)),  # Monday -> Tuesday
        (date(2026, 12, 10), date(2026, 12, 11)),  # Thursday -> Friday
        (date(2026, 12, 11), date(2026, 12, 14)),  # Friday -> Monday
        (date(2026, 12, 12), date(2026, 12, 14)),  # Saturday -> Monday
        (date(2026, 12, 13), date(2026, 12, 14)),  # Sunday -> Monday
        (date(2026, 12, 31), date(2027, 1, 1)),  # Thursday -> Friday, across the year
    ],
)
def test_next_working_day(today: date, expected: date) -> None:
    assert _next_working_day(today) == expected


@pytest.mark.parametrize(
    ("day", "working"),
    [
        (date(2026, 12, 11), True),  # Friday
        (date(2026, 12, 12), False),  # Saturday
        (date(2026, 12, 13), False),  # Sunday
        (date(2026, 12, 14), True),  # Monday
    ],
)
def test_is_working_day(day: date, working: bool) -> None:
    assert _is_working_day(day) is working
