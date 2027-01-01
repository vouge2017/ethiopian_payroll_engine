"""Display helpers for Ethiopian time (EAT, Africa/Addis_Ababa, UTC+3, no DST).

Storage stays UTC. Every visible date and time for an instant must be derived
from the same EAT-converted value, so a timestamp late in the UTC day (for
example 22:30 UTC) shows the next day in both the Gregorian and Ethiopian
calendars and the matching time (01:30 EAT), never a UTC date next to an EAT
time.
"""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

EAT = ZoneInfo('Africa/Addis_Ababa')


def to_eat(value):
    """Return ``value`` converted to EAT, or ``None`` when empty/unparseable.

    Naive datetimes (and strings without an offset) are treated as UTC, which
    is how the database stores timestamps.
    """
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(EAT)


def format_eat_time(value):
    """Time only, e.g. ``'18:38 EAT'``."""
    eat = to_eat(value)
    return eat.strftime('%H:%M EAT') if eat else ''


def format_eat_stamp(value):
    """Date and time for exports, e.g. ``'2026-08-01 01:30:00 EAT'``."""
    eat = to_eat(value)
    return eat.strftime('%Y-%m-%d %H:%M:%S EAT') if eat else ''
