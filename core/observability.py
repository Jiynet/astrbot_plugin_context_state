"""Minimal structured telemetry boundary for the Engine core."""

from __future__ import annotations

from typing import Protocol


class TelemetrySink(Protocol):
    """Receive privacy-safe structured runtime events."""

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
        """Record one event without message text, state cards, or payloads."""
        ...


class NullTelemetry:
    """Discard all telemetry events."""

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
        """Discard one telemetry event."""
        return None
