"""Deterministic local-time and Baseline schedule policies."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from .errors import TemporalRuleError
from .models import require_timezone


def local_time_to_utc(
    local_date: date,
    hour: int,
    minute: int,
    timezone: str,
    *,
    fold: int = 0,
) -> datetime:
    """Convert a local wall time to UTC with explicit DST behavior.

    Ambiguous repeated wall times use ``fold=0`` first occurrence by default.
    Nonexistent wall times during a DST jump raise TemporalRuleError.

    Args:
        local_date: Calendar date in the target timezone.
        hour: Local hour from 0 to 23.
        minute: Local minute from 0 to 59.
        timezone: IANA timezone name.
        fold: 0 for first occurrence, 1 for second ambiguous occurrence.

    Returns:
        The converted UTC datetime.

    Raises:
        TemporalRuleError: If timezone/time is invalid or locally nonexistent.
    """
    zone = require_timezone(timezone)
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise TemporalRuleError(f"Invalid local time: {hour:02d}:{minute:02d}")
    naive = datetime.combine(local_date, time(hour, minute))
    aware = naive.replace(tzinfo=zone, fold=fold)
    utc_value = aware.astimezone(UTC)
    roundtrip = utc_value.astimezone(zone).replace(tzinfo=None)
    if roundtrip != naive:
        raise TemporalRuleError(
            f"Local time {naive.isoformat()} does not exist in {timezone}"
        )
    return utc_value


def local_day_bounds(
    value: datetime,
    timezone: str,
) -> tuple[datetime, datetime]:
    """Return [local midnight, next local midnight) in UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise TemporalRuleError("Local day boundary requires an aware datetime")
    zone = require_timezone(timezone)
    local_date = value.astimezone(zone).date()
    start = local_time_to_utc(local_date, 0, 0, timezone)
    end = local_time_to_utc(local_date + timedelta(days=1), 0, 0, timezone)
    return start, end


def evening_bounds(
    value: datetime,
    timezone: str,
) -> tuple[datetime, datetime]:
    """Return [18:00 local, next local midnight) in UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise TemporalRuleError("Evening boundary requires an aware datetime")
    zone = require_timezone(timezone)
    local_date = value.astimezone(zone).date()
    start = local_time_to_utc(local_date, 18, 0, timezone)
    _, end = local_day_bounds(value, timezone)
    return start, end


def baseline_schedule_contains(
    value: dict[str, Any],
    at: datetime,
    timezone: str,
) -> tuple[bool, datetime | None, datetime | None]:
    """Evaluate a confirmed work schedule, including overnight shifts.

    Schedule values use ``weekdays``, ``start`` and ``end`` keys. A shift whose
    end is not after its start crosses local midnight. Ambiguous repeated wall
    times use the first occurrence; nonexistent times raise TemporalRuleError.

    Args:
        value: Confirmed Baseline value.
        at: Target aware time.
        timezone: Effective subject IANA timezone.

    Returns:
        ``(active, interval_start, interval_end)`` for the target time.

    Raises:
        TemporalRuleError: If the schedule or a local boundary is invalid.
    """
    if at.tzinfo is None or at.utcoffset() is None:
        raise TemporalRuleError("Baseline evaluation requires an aware datetime")
    zone = require_timezone(timezone)
    weekdays = value.get("weekdays")
    if not isinstance(weekdays, list) or any(
        not isinstance(day, int) or not 0 <= day <= 6 for day in weekdays
    ):
        raise TemporalRuleError("Baseline weekdays must contain integers 0 through 6")
    start_text = value.get("start")
    end_text = value.get("end")
    if not isinstance(start_text, str) or not isinstance(end_text, str):
        raise TemporalRuleError("Baseline start and end must be local time strings")
    try:
        start_time = time.fromisoformat(start_text)
        end_time = time.fromisoformat(end_text)
    except ValueError as exc:
        raise TemporalRuleError("Baseline start/end time format is invalid") from exc
    if start_time.second or end_time.second:
        raise TemporalRuleError("Baseline schedule boundaries use minute precision")
    if start_time == end_time:
        raise TemporalRuleError("Baseline start and end must differ")

    target_utc = at.astimezone(UTC)
    local_date = at.astimezone(zone).date()
    for shift_date in (local_date - timedelta(days=1), local_date):
        if shift_date.weekday() not in weekdays:
            continue
        end_date = (
            shift_date if end_time > start_time else shift_date + timedelta(days=1)
        )
        start_utc = local_time_to_utc(
            shift_date,
            start_time.hour,
            start_time.minute,
            timezone,
        )
        end_utc = local_time_to_utc(
            end_date,
            end_time.hour,
            end_time.minute,
            timezone,
        )
        if start_utc <= target_utc < end_utc:
            return True, start_utc, end_utc
    return False, None, None
