"""
The clock of the app: read the current time through `now()` only.

    from ..core.clock import now

    updated_at = now()

One function, so that tests can set the current moment by replacing `now` where it is imported.
Always an aware datetime in UTC; convert it to a local zone where a calendar day is needed.
"""

from datetime import UTC, datetime


def now() -> datetime:
    """Return the current moment as an aware datetime in UTC."""
    return datetime.now(UTC)
