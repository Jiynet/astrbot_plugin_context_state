"""Clock abstraction for deterministic UTC time."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol


class Clock(Protocol):
    """Provide the current time for Engine operations."""

    def now(self) -> datetime:
        """Return the current time.

        Returns:
            A timezone-aware datetime. Engine normalizes it to UTC.
        """
        ...


class SystemClock:
    """Default Clock backed by the system UTC clock."""

    def now(self) -> datetime:
        """Return the current UTC time.

        Returns:
            A timezone-aware datetime in UTC.
        """
        return datetime.now(UTC)
