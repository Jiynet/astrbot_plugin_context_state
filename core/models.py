"""Core models for persisted Observations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

SourceKind = Literal[
    "user_expression",
    "host_observation",
    "plugin",
    "system",
]
ExtractionMethod = Literal["rule", "llm", "structured_api"]
ProcessingStatus = Literal["pending", "processed", "rejected", "failed"]


@dataclass(frozen=True, slots=True)
class Observation:
    """A structured observation before any domain interpretation.

    Attributes:
        id: Unique observation identifier.
        subject_id: Opaque subject identifier owned by the host adapter.
        domain: Domain name such as ``temporal``.
        observation_type: Domain-defined observation type.
        payload: JSON-compatible structured data. Do not store raw chat text by
            default.
        source_kind: Category of the observation source.
        observed_at: Time at which the system observed the information. If
            omitted, the Engine stamps it from its Clock.
        source_id: Optional stable source identifier such as a host message ID.
        occurred_at: Optional time at which the event happened in the real world.
        extraction_method: How the structured observation was extracted.
        extraction_confidence: Optional extractor confidence in the range 0 to 1.
        confidence: Optional source confidence in the range 0 to 1.
        raw_reference: Optional opaque reference without raw message content.
        processing_status: Processing state. New observations start pending.
        idempotency_key: Optional deduplication key scoped to the subject.
    """

    id: str
    subject_id: str
    domain: str
    observation_type: str
    payload: dict[str, Any]
    source_kind: SourceKind
    observed_at: datetime | None = None
    source_id: str | None = None
    occurred_at: datetime | None = None
    extraction_method: ExtractionMethod = "rule"
    extraction_confidence: float | None = None
    confidence: float | None = None
    raw_reference: str | None = None
    processing_status: ProcessingStatus = "pending"
    idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class ObservationSaveResult:
    """Result of persisting an Observation.

    Attributes:
        observation: The normalized observation stored in persistence.
        created: Whether this call inserted a new row.
    """

    observation: Observation
    created: bool
