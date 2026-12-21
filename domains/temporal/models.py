"""Temporal domain constants and time boundary helpers."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import TemporalRuleError

DOMAIN = "temporal"

SLEEP_STARTED = "sleep_started"
AWAKE = "awake"
WORK_STARTED = "work_started"
WORK_ENDED = "work_ended"

SLEEP_DIMENSION = "sleep"
WORK_DIMENSION = "work"

SLEEP_MAX_DURATION = timedelta(hours=12)


def require_timezone(name: str) -> ZoneInfo:
    """Resolve an IANA timezone name without server-local fallback.

    Args:
        name: IANA timezone name such as ``Asia/Shanghai``.

    Returns:
        The resolved ZoneInfo object.

    Raises:
        TemporalRuleError: If the timezone is empty or unknown.
    """
    if not isinstance(name, str) or not name.strip():
        raise TemporalRuleError("Temporal timezone must be a non-empty IANA name")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise TemporalRuleError(f"Unknown IANA timezone: {name}") from exc


def end_of_local_day(value: datetime, timezone: str) -> datetime:
    """Return the next local midnight in UTC.

    Args:
        value: An aware datetime to interpret in the user's timezone.
        timezone: IANA timezone name.

    Returns:
        The exclusive end of the local calendar day converted to UTC.

    Raises:
        TemporalRuleError: If the value is naive or timezone is invalid.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise TemporalRuleError("Temporal time boundary requires an aware datetime")
    zone = require_timezone(timezone)
    local_date = value.astimezone(zone).date()
    next_local_midnight = datetime.combine(
        local_date + timedelta(days=1),
        time.min,
        tzinfo=zone,
    )
    return next_local_midnight.astimezone(UTC)
