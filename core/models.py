"""Core models for persisted Observations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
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


FactStatus = Literal["active", "superseded", "revoked"]
BaselineStatus = Literal["active", "superseded", "revoked"]
ExceptionStatus = Literal["active", "superseded", "revoked"]
CandidateStatus = Literal["pending", "confirmed", "rejected", "expired"]
AssertionKind = Literal["observed", "expected", "unknown"]
ExpirationBasis = Literal["explicit", "baseline_schedule", "default_ttl"]
AuditAction = Literal[
    "created",
    "superseded",
    "revoked",
    "corrected",
    "confirmed",
    "rejected",
]


def _datetime_to_dict(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


@dataclass(frozen=True, slots=True)
class StateFact:
    """A durable, time-bounded fact derived from an Observation.

    Attributes:
        id: Unique fact identifier.
        subject_id: Subject that owns the fact.
        domain: Domain that defines the fact semantics.
        key: Dimension or key within the domain.
        value: JSON-compatible fact value.
        source_observation_id: Observation that produced the fact.
        source_type: Source category copied from the Observation.
        confidence: Optional source confidence.
        valid_from: Inclusive reality-time start.
        valid_to: Exclusive reality-time end, or None when no end is known.
        created_at: System time at which the fact was recorded.
        status: Business lifecycle state, independent of time expiry.
        created_by: Actor or rule that created the fact.
        supersedes_fact_id: Previous fact replaced by this fact.
        expiration_basis: Why ``valid_to`` has its value, when known.
    """

    id: str
    subject_id: str
    domain: str
    key: str
    value: Any
    source_observation_id: str | None
    source_type: str
    confidence: float | None
    valid_from: datetime
    valid_to: datetime | None
    created_at: datetime
    status: FactStatus
    created_by: str | None = None
    supersedes_fact_id: str | None = None
    expiration_basis: ExpirationBasis | None = None

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""
        return {
            "id": self.id,
            "subject_id": self.subject_id,
            "domain": self.domain,
            "key": self.key,
            "value": self.value,
            "source_observation_id": self.source_observation_id,
            "source_type": self.source_type,
            "confidence": self.confidence,
            "valid_from": _datetime_to_dict(self.valid_from),
            "valid_to": _datetime_to_dict(self.valid_to),
            "created_at": _datetime_to_dict(self.created_at),
            "status": self.status,
            "created_by": self.created_by,
            "supersedes_fact_id": self.supersedes_fact_id,
            "expiration_basis": self.expiration_basis,
        }


@dataclass(frozen=True, slots=True)
class StateAudit:
    """An audit entry for a Fact lifecycle change."""

    id: str
    subject_id: str
    domain: str
    object_type: str
    object_id: str
    action: AuditAction
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    reason: str
    source_observation_id: str | None
    actor: str
    occurred_at: datetime
    effective_at: datetime

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""
        return {
            "id": self.id,
            "subject_id": self.subject_id,
            "domain": self.domain,
            "object_type": self.object_type,
            "object_id": self.object_id,
            "action": self.action,
            "before": self.before,
            "after": self.after,
            "reason": self.reason,
            "source_observation_id": self.source_observation_id,
            "actor": self.actor,
            "occurred_at": _datetime_to_dict(self.occurred_at),
            "effective_at": _datetime_to_dict(self.effective_at),
        }


@dataclass(frozen=True, slots=True)
class StateException:
    """A temporary user exception that can override a Baseline."""

    id: str
    subject_id: str
    domain: str
    key: str
    value: Any
    valid_from: datetime
    valid_to: datetime
    status: ExceptionStatus
    source_observation_id: str | None
    created_at: datetime
    supersedes_exception_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""
        return {
            "id": self.id,
            "subject_id": self.subject_id,
            "domain": self.domain,
            "key": self.key,
            "value": self.value,
            "valid_from": _datetime_to_dict(self.valid_from),
            "valid_to": _datetime_to_dict(self.valid_to),
            "status": self.status,
            "source_observation_id": self.source_observation_id,
            "created_at": _datetime_to_dict(self.created_at),
            "supersedes_exception_id": self.supersedes_exception_id,
        }


@dataclass(frozen=True, slots=True)
class StateBaseline:
    """A user-confirmed long-term Temporal Baseline version."""

    id: str
    subject_id: str
    domain: str
    value: dict[str, Any]
    timezone: str
    valid_from: datetime
    valid_to: datetime | None
    version: int
    status: BaselineStatus
    source_observation_ids: tuple[str, ...]
    confirmed_at: datetime | None
    supersedes_baseline_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""
        return {
            "id": self.id,
            "subject_id": self.subject_id,
            "domain": self.domain,
            "value": dict(self.value),
            "timezone": self.timezone,
            "valid_from": _datetime_to_dict(self.valid_from),
            "valid_to": _datetime_to_dict(self.valid_to),
            "version": self.version,
            "status": self.status,
            "source_observation_ids": list(self.source_observation_ids),
            "confirmed_at": _datetime_to_dict(self.confirmed_at),
            "supersedes_baseline_id": self.supersedes_baseline_id,
        }


@dataclass(frozen=True, slots=True)
class BaselineChangeCandidate:
    """A proposed Baseline change that requires explicit user confirmation."""

    id: str
    subject_id: str
    domain: str
    proposed_value: dict[str, Any]
    timezone: str
    proposed_valid_from: datetime
    generated_at: datetime
    evidence_ids: tuple[str, ...]
    algorithm_version: str
    status: CandidateStatus
    confirmed_at: datetime | None = None

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""
        return {
            "id": self.id,
            "subject_id": self.subject_id,
            "domain": self.domain,
            "proposed_value": dict(self.proposed_value),
            "timezone": self.timezone,
            "proposed_valid_from": _datetime_to_dict(self.proposed_valid_from),
            "generated_at": _datetime_to_dict(self.generated_at),
            "evidence_ids": list(self.evidence_ids),
            "algorithm_version": self.algorithm_version,
            "status": self.status,
            "confirmed_at": _datetime_to_dict(self.confirmed_at),
        }


@dataclass(frozen=True, slots=True)
class StateCorrection:
    """An explicit, subject-authorized correction request."""

    id: str
    subject_id: str
    domain: str
    action: Literal["revoke_all", "set_state"]
    state: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class ProcessingDecision:
    """Domain decision to create and/or supersede state facts."""

    new_fact: StateFact | None = None
    superseded_fact_ids: tuple[str, ...] = ()
    revoked_fact_ids: tuple[str, ...] = ()
    new_exception: StateException | None = None
    superseded_exception_ids: tuple[str, ...] = ()
    revoked_exception_ids: tuple[str, ...] = ()
    baseline_candidate: BaselineChangeCandidate | None = None
    audit_entries: tuple[StateAudit, ...] = ()


@dataclass(frozen=True, slots=True)
class StateClaim:
    """One dimension-level projection claim with explicit epistemic provenance.

    Attributes:
        key: Dimension or attribute key.
        state: State label for this dimension.
        attribute_value: Value exposed for the dimension attribute.
        assertion_kind: Whether the claim is observed, expected, or unknown.
        basis: Domain-defined evidence category.
        valid_until: Exclusive reality-time end for this claim.
        expiration_basis: Why ``valid_until`` has its value, when known.
        evidence_ids: Sources supporting this claim.
        uncertainty: Optional explanation of what remains unconfirmed.
    """

    key: str
    state: Any
    attribute_value: Any
    assertion_kind: AssertionKind
    basis: str | None = None
    valid_until: datetime | None = None
    expiration_basis: ExpirationBasis | None = None
    evidence_ids: tuple[str, ...] = ()
    uncertainty: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""
        return {
            "key": self.key,
            "state": self.state,
            "attribute_value": self.attribute_value,
            "assertion_kind": self.assertion_kind,
            "basis": self.basis,
            "valid_until": _datetime_to_dict(self.valid_until),
            "expiration_basis": self.expiration_basis,
            "evidence_ids": list(self.evidence_ids),
            "uncertainty": self.uncertainty,
        }


@dataclass(frozen=True, slots=True)
class StateProjection:
    """A read-only state calculation for one subject and domain.

    Attributes:
        state: Primary state label for backwards-compatible top-level readers.
        attributes: Flattened attribute values for backwards-compatible readers.
        claims: Dimension-level claims that preserve observed/expected semantics.
    """

    subject_id: str
    domain: str
    state: str
    attributes: Mapping[str, Any]
    confidence: float | None = None
    evidence_ids: tuple[str, ...] = ()
    as_of: datetime | None = None
    valid_until: datetime | None = None
    uncertainty: str | None = None
    basis: str | None = None
    reason: str | None = None
    state_version: int | None = None
    context_version: int | None = None
    claims: tuple[StateClaim, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""
        return {
            "subject_id": self.subject_id,
            "domain": self.domain,
            "state": self.state,
            "attributes": dict(self.attributes),
            "confidence": self.confidence,
            "evidence_ids": list(self.evidence_ids),
            "as_of": _datetime_to_dict(self.as_of),
            "valid_until": _datetime_to_dict(self.valid_until),
            "uncertainty": self.uncertainty,
            "basis": self.basis,
            "reason": self.reason,
            "state_version": self.state_version,
            "context_version": self.context_version,
            "claims": [claim.to_dict() for claim in self.claims],
        }


@dataclass(frozen=True, slots=True)
class ContextSnapshot:
    """Read-only collection of requested domain projections."""

    subject_id: str
    generated_at: datetime
    timezone: str
    projections: Mapping[str, StateProjection]
    snapshot_id: str
    state_version: int = 0
    context_version: int = 0
    timezone_source: str = "caller"
    stale: bool = False
    schema_version: int = 2

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation."""
        return {
            "subject_id": self.subject_id,
            "generated_at": _datetime_to_dict(self.generated_at),
            "timezone": self.timezone,
            "projections": {
                domain: projection.to_dict()
                for domain, projection in sorted(self.projections.items())
            },
            "snapshot_id": self.snapshot_id,
            "state_version": self.state_version,
            "context_version": self.context_version,
            "timezone_source": self.timezone_source,
            "stale": self.stale,
            "schema_version": self.schema_version,
        }


def immutable_mapping(values: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return a shallow immutable mapping copy."""
    return MappingProxyType(dict(values))
