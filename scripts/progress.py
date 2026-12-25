"""Practice-streak rules: a streak counts consecutive calendar days, not saves.

Pure logic; callers supply today's date.
"""

from __future__ import annotations

from datetime import date, datetime


def _last_day(last_session: str | None) -> date | None:
    """Local calendar day of an ISO timestamp, or None if absent/unparseable."""
    if not isinstance(last_session, str):
        return None
    try:
        return datetime.fromisoformat(last_session).astimezone().date()
    except ValueError:
        return None


def next_streak(streak: int, last_session: str | None, today: date) -> int:
    """Streak after practising today."""
    last = _last_day(last_session)
    if last is None:
        return 1
    gap = (today - last).days
    if gap <= 0:
        return max(1, streak)
    return streak + 1 if gap == 1 else 1


def current_streak(streak: int, last_session: str | None, today: date) -> int:
    """Streak to display: 0 once a full day has been missed."""
    last = _last_day(last_session)
    if last is None or (today - last).days > 1:
        return 0
    return streak
