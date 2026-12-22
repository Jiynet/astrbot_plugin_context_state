"""Privacy-safe structured telemetry for AstrBot logs and counters."""

from __future__ import annotations

import hashlib
import logging
from collections import Counter


class AstrBotTelemetry:
    """Keep counters and emit privacy-safe debug log events."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self.counters: Counter[str] = Counter()

    def record(
        self,
        event: str,
        *,
        subject_id: str | None = None,
        domain: str | None = None,
        reason_code: str | None = None,
        duration_ms: float | None = None,
        schema_version: int | None = None,
    ) -> None:
        """Increment one event and emit a redacted debug record."""
        self.counters[event] += 1
        subject_ref = (
            hashlib.sha256(subject_id.encode("utf-8")).hexdigest()[:12]
            if subject_id is not None
            else None
        )
        self._logger.debug(
            "context_state event=%s subject_ref=%s domain=%s "
            "reason_code=%s duration_ms=%s schema_version=%s",
            event,
            subject_ref,
            domain,
            reason_code,
            f"{duration_ms:.2f}" if duration_ms is not None else None,
            schema_version,
        )
