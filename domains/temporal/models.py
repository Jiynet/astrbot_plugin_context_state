"""Temporal domain constants and time boundary helpers."""

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import TemporalRuleError

DOMAIN = "temporal"

SLEEP_STARTED = "sleep_started"
AWAKE = "awake"
WORK_STARTED = "work_started"
WORK_ENDED = "work_ended"
EXCEPTION_CREATED = "exception_created"
BASELINE_CANDIDATE_REQUESTED = "baseline_candidate_requested"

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
