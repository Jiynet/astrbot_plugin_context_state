"""Read-only Temporal state resolution."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ...core.models import (
    AssertionKind,
    ExpirationBasis,
    StateBaseline,
    StateClaim,
    StateException,
    StateFact,
    StateProjection,
    immutable_mapping,
)
from .errors import TemporalRuleError
from .models import DOMAIN, SCHEDULED_WORK, require_timezone
from .policies import baseline_schedule_contains


@dataclass(frozen=True, slots=True)
class _Candidate:
    key: str
    state_value: Any
    attribute_value: Any
    priority: int
    basis: str
    assertion_kind: AssertionKind
    effective_from: datetime
    created_at: datetime
    id: str
    confidence: float | None
    valid_until: datetime | None
    expiration_basis: ExpirationBasis | None
    uncertainty: str | None
    reason: str


class TemporalResolver:
    """Resolve current Temporal state with explicit priority rules."""

    domain = DOMAIN

    async def resolve(
        self,
        subject_id: str,
        at: datetime,
        facts: list[StateFact],
        *,
        timezone: str,
        exceptions: list[StateException] | None = None,
        baselines: list[StateBaseline] | None = None,
    ) -> StateProjection:
        """Calculate a deterministic Temporal Projection.

        Priority within a dimension is user correction, explicit event or
        exception, then confirmed Baseline inference. Expired records stop
        contributing without creating an opposite state.
        """
        if at.tzinfo is None or at.utcoffset() is None:
            raise TemporalRuleError("Temporal resolution time must be timezone-aware")
        target_time = at.astimezone(UTC)
        require_timezone(timezone)

        candidates: list[_Candidate] = []
        for fact in facts:
            if not self._fact_valid(fact, subject_id, target_time):
                continue
            is_correction = (
                fact.source_type == "user_correction"
                or fact.created_by == "user_correction"
            )
            candidates.append(
                _Candidate(
                    key=fact.key,
                    state_value=fact.value,
                    attribute_value=fact.value,
                    priority=1 if is_correction else 2,
                    basis="correction" if is_correction else "explicit_fact",
                    assertion_kind="observed",
                    effective_from=fact.valid_from,
                    created_at=fact.created_at,
                    id=fact.id,
                    confidence=fact.confidence,
                    valid_until=fact.valid_to,
                    expiration_basis=fact.expiration_basis,
                    uncertainty=("Explicit user correction" if is_correction else None),
                    reason=(
                        f"User correction {fact.id} sets {fact.key}={fact.value}"
                        if is_correction
                        else f"Latest explicit fact {fact.id} selects "
                        f"{fact.key}={fact.value}"
                    ),
                )
            )

        for exception in exceptions or []:
            if not self._exception_valid(exception, subject_id, target_time):
                continue
            candidates.append(
                _Candidate(
                    key=exception.key,
                    state_value=exception.value,
                    attribute_value=exception.value,
                    priority=2,
                    basis="exception",
                    assertion_kind="observed",
                    effective_from=exception.valid_from,
                    created_at=exception.created_at,
                    id=exception.id,
                    confidence=None,
                    valid_until=exception.valid_to,
                    expiration_basis="explicit",
                    uncertainty=None,
                    reason=(
                        f"Temporary exception {exception.id} sets "
                        f"{exception.key}={exception.value}"
                    ),
                )
            )

        baseline_error: str | None = None
        work_covered = any(candidate.key == "work" for candidate in candidates)
        unavailable = any(
            candidate.key == "availability" and candidate.attribute_value == "off"
            for candidate in candidates
        )
        sleeping = any(
            candidate.key == "sleep" and candidate.attribute_value == "sleeping"
            for candidate in candidates
        )
        if not work_covered and not unavailable and not sleeping:
            for baseline in baselines or []:
                if not self._baseline_valid(baseline, subject_id, target_time):
                    continue
                try:
                    active, interval_start, interval_end = baseline_schedule_contains(
                        baseline.value,
                        target_time,
                        timezone,
                    )
                except TemporalRuleError as exc:
                    baseline_error = str(exc)
                    continue
                if not active or interval_start is None or interval_end is None:
                    continue
                candidates.append(
                    _Candidate(
                        key="work",
                        state_value=SCHEDULED_WORK,
                        attribute_value="scheduled",
                        priority=3,
                        basis="baseline",
                        assertion_kind="expected",
                        effective_from=interval_start,
                        created_at=baseline.confirmed_at or baseline.valid_from,
                        id=baseline.id,
                        confidence=None,
                        valid_until=interval_end,
                        expiration_basis="baseline_schedule",
                        uncertainty=(
                            "Derived from a confirmed work schedule; "
                            "actual activity is not confirmed"
                        ),
                        reason=(
                            f"Confirmed Baseline {baseline.id} places the target "
                            "time inside the scheduled work period"
                        ),
                    )
                )

        if not candidates:
            return StateProjection(
                subject_id=subject_id,
                domain=DOMAIN,
                state="unknown",
                attributes=immutable_mapping({}),
                as_of=target_time,
                uncertainty=(
                    baseline_error
                    or "No currently valid explicit or confirmed Temporal state"
                ),
                basis="none",
                reason=(
                    "A Baseline boundary could not be resolved safely"
                    if baseline_error
                    else "No active state applies at the requested time"
                ),
                evidence_ids=(),
            )

        by_key: dict[str, list[_Candidate]] = {}
        for candidate in candidates:
            by_key.setdefault(candidate.key, []).append(candidate)

        selected: dict[str, _Candidate] = {}
        attributes: dict[str, Any] = {}
        conflict_ids: list[str] = []
        claims: list[StateClaim] = []
        for key, key_candidates in sorted(by_key.items()):
            highest_priority = min(candidate.priority for candidate in key_candidates)
            top = [
                candidate
                for candidate in key_candidates
                if candidate.priority == highest_priority
            ]
            tokens = {self._value_token(candidate.attribute_value) for candidate in top}
            if len(tokens) > 1:
                attributes[key] = "unknown"
                ids = tuple(sorted(candidate.id for candidate in top))
                conflict_ids.extend(ids)
                claims.append(
                    StateClaim(
                        key=key,
                        state="unknown",
                        attribute_value="unknown",
                        assertion_kind="unknown",
                        basis="conflict",
                        uncertainty=(
                            "Conflicting explicit Temporal sources are valid together"
                        ),
                        evidence_ids=ids,
                    )
                )
                continue
            chosen = max(
                top,
                key=lambda candidate: (
                    candidate.effective_from,
                    candidate.created_at,
                    candidate.id,
                ),
            )
            selected[key] = chosen
            if isinstance(chosen.state_value, str):
                attributes[key] = chosen.attribute_value
                claims.append(
                    StateClaim(
                        key=key,
                        state=chosen.state_value,
                        attribute_value=chosen.attribute_value,
                        assertion_kind=chosen.assertion_kind,
                        basis=chosen.basis,
                        valid_until=chosen.valid_until,
                        expiration_basis=chosen.expiration_basis,
                        evidence_ids=(chosen.id,),
                        uncertainty=chosen.uncertainty,
                    )
                )
            else:
                attributes[key] = "unknown"
                claims.append(
                    StateClaim(
                        key=key,
                        state="unknown",
                        attribute_value="unknown",
                        assertion_kind="unknown",
                        basis=chosen.basis,
                        evidence_ids=(chosen.id,),
                        uncertainty=(
                            "Selected Temporal source has an unsupported value"
                        ),
                    )
                )

        if conflict_ids:
            return StateProjection(
                subject_id=subject_id,
                domain=DOMAIN,
                state="unknown",
                attributes=immutable_mapping(attributes),
                as_of=target_time,
                uncertainty="Conflicting explicit Temporal sources are valid together",
                basis="conflict",
                reason="Multiple same-priority sources disagree within one dimension",
                evidence_ids=tuple(sorted(conflict_ids)),
                claims=tuple(sorted(claims, key=lambda claim: claim.key)),
            )

        primary = max(
            selected.values(),
            key=lambda candidate: (
                candidate.effective_from,
                candidate.created_at,
                candidate.id,
            ),
        )
        if not isinstance(primary.state_value, str):
            return StateProjection(
                subject_id=subject_id,
                domain=DOMAIN,
                state="unknown",
                attributes=immutable_mapping(attributes),
                as_of=target_time,
                uncertainty="Selected Temporal source has an unsupported value",
                basis=primary.basis,
                reason=f"Source {primary.id} does not contain a state string",
                evidence_ids=(primary.id,),
                claims=tuple(sorted(claims, key=lambda claim: claim.key)),
            )

        return StateProjection(
            subject_id=subject_id,
            domain=DOMAIN,
            state=primary.state_value,
            attributes=immutable_mapping(attributes),
            confidence=primary.confidence,
            evidence_ids=(primary.id,),
            as_of=target_time,
            valid_until=primary.valid_until,
            uncertainty=primary.uncertainty,
            basis=primary.basis,
            reason=primary.reason,
            claims=tuple(sorted(claims, key=lambda claim: claim.key)),
        )

    @staticmethod
    def _fact_valid(fact: StateFact, subject_id: str, at: datetime) -> bool:
        return (
            fact.subject_id == subject_id
            and fact.domain == DOMAIN
            and fact.status == "active"
            and fact.valid_from <= at
            and (fact.valid_to is None or at < fact.valid_to)
        )

    @staticmethod
    def _exception_valid(
        exception: StateException,
        subject_id: str,
        at: datetime,
    ) -> bool:
        return (
            exception.subject_id == subject_id
            and exception.domain == DOMAIN
            and exception.status == "active"
            and exception.valid_from <= at < exception.valid_to
        )

    @staticmethod
    def _baseline_valid(
        baseline: StateBaseline,
        subject_id: str,
        at: datetime,
    ) -> bool:
        return (
            baseline.subject_id == subject_id
            and baseline.domain == DOMAIN
            and baseline.status == "active"
            and baseline.valid_from <= at
            and (baseline.valid_to is None or at < baseline.valid_to)
        )

    @staticmethod
    def _value_token(value: Any) -> str:
        try:
            return json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except TypeError:
            return repr(value)
