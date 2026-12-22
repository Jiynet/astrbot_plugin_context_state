"""Authorized Temporal correction planning."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from ...core.errors import CorrectionError
from ...core.models import (
    ProcessingDecision,
    StateAudit,
    StateCorrection,
    StateException,
    StateFact,
)
from .models import DOMAIN, require_timezone
from .policies import local_day_bounds

_STATE_MAP: dict[str, tuple[str, str]] = {
    "sleeping": ("sleep", "sleeping"),
    "睡觉": ("sleep", "sleeping"),
    "睡眠": ("sleep", "sleeping"),
    "awake": ("sleep", "awake"),
    "清醒": ("sleep", "awake"),
    "醒了": ("sleep", "awake"),
    "working": ("work", "working"),
    "工作": ("work", "working"),
    "上班": ("work", "working"),
    "off": ("availability", "off"),
    "休息": ("availability", "off"),
    "请假": ("availability", "off"),
}
_REVOKE_VALUES = {"撤销", "unknown"}


class TemporalCorrector:
    """Translate user corrections into auditable fact and exception changes."""

    domain = DOMAIN

    def plan_correction(
        self,
        correction: StateCorrection,
        active_facts: list[StateFact],
        active_exceptions: list[StateException],
        *,
        at: datetime,
        timezone: str,
    ) -> ProcessingDecision:
        """Plan a correction without performing persistence I/O.

        Args:
            correction: Subject-authorized correction request.
            active_facts: Active facts for the subject/domain.
            active_exceptions: Active exceptions for the subject/domain.
            at: Processing time in UTC.
            timezone: Effective user IANA timezone.

        Returns:
            An atomic change plan for the repository.

        Raises:
            CorrectionError: If the requested state or time is invalid.
        """
        require_timezone(timezone)
        if correction.domain != DOMAIN:
            raise CorrectionError("Correction domain does not match Temporal")
        if at.tzinfo is None or at.utcoffset() is None:
            raise CorrectionError("Correction time must be timezone-aware")
        processing_at = at.astimezone(UTC)
        relevant_facts = [
            fact
            for fact in active_facts
            if fact.subject_id == correction.subject_id
            and fact.domain == DOMAIN
            and fact.status == "active"
        ]
        relevant_exceptions = [
            exception
            for exception in active_exceptions
            if exception.subject_id == correction.subject_id
            and exception.domain == DOMAIN
            and exception.status == "active"
        ]

        if correction.action == "revoke_all" or (
            correction.state is not None
            and correction.state.casefold() in _REVOKE_VALUES
        ):
            return self._revoke_all(
                correction,
                relevant_facts,
                relevant_exceptions,
                processing_at=processing_at,
            )

        if correction.state is None:
            raise CorrectionError("State correction requires a state value")
        mapped = _STATE_MAP.get(correction.state.strip().casefold())
        if mapped is None:
            raise CorrectionError(
                f"Unsupported Temporal correction state: {correction.state}"
            )
        dimension, state = mapped
        return self._set_state(
            correction,
            dimension,
            state,
            relevant_facts,
            relevant_exceptions,
            processing_at=processing_at,
            timezone=timezone,
        )

    @staticmethod
    def _revoke_all(
        correction: StateCorrection,
        facts: list[StateFact],
        exceptions: list[StateException],
        *,
        processing_at: datetime,
    ) -> ProcessingDecision:
        audits: list[StateAudit] = []
        for fact in facts:
            revoked = replace(fact, status="revoked")
            audits.append(
                StateAudit(
                    id=f"audit:{correction.id}:fact-revoked:{fact.id}",
                    subject_id=fact.subject_id,
                    domain=DOMAIN,
                    object_type="state_fact",
                    object_id=fact.id,
                    action="revoked",
                    before=fact.to_dict(),
                    after=revoked.to_dict(),
                    reason=correction.reason,
                    source_observation_id=None,
                    actor="user",
                    occurred_at=processing_at,
                    effective_at=processing_at,
                )
            )
        for exception in exceptions:
            revoked_exception = replace(exception, status="revoked")
            audits.append(
                StateAudit(
                    id=f"audit:{correction.id}:exception-revoked:{exception.id}",
                    subject_id=exception.subject_id,
                    domain=DOMAIN,
                    object_type="state_exception",
                    object_id=exception.id,
                    action="revoked",
                    before=exception.to_dict(),
                    after=revoked_exception.to_dict(),
                    reason=correction.reason,
                    source_observation_id=None,
                    actor="user",
                    occurred_at=processing_at,
                    effective_at=processing_at,
                )
            )
        return ProcessingDecision(
            revoked_fact_ids=tuple(fact.id for fact in facts),
            revoked_exception_ids=tuple(exception.id for exception in exceptions),
            audit_entries=tuple(audits),
        )

    @staticmethod
    def _set_state(
        correction: StateCorrection,
        dimension: str,
        state: str,
        facts: list[StateFact],
        exceptions: list[StateException],
        *,
        processing_at: datetime,
        timezone: str,
    ) -> ProcessingDecision:
        conflicting_facts = sorted(
            (fact for fact in facts if fact.key == dimension),
            key=lambda fact: (fact.created_at, fact.id),
        )
        conflicting_exceptions = sorted(
            (exception for exception in exceptions if exception.key == dimension),
            key=lambda exception: (exception.created_at, exception.id),
        )
        valid_to = local_day_bounds(processing_at, timezone)[1]
        new_fact = StateFact(
            id=f"fact:{correction.id}",
            subject_id=correction.subject_id,
            domain=DOMAIN,
            key=dimension,
            value=state,
            source_observation_id=None,
            source_type="user_correction",
            confidence=None,
            valid_from=processing_at,
            valid_to=valid_to,
            created_at=processing_at,
            status="active",
            created_by="user_correction",
            supersedes_fact_id=(
                conflicting_facts[-1].id if conflicting_facts else None
            ),
            expiration_basis="default_ttl",
        )
        audits: list[StateAudit] = [
            StateAudit(
                id=f"audit:{correction.id}:fact-corrected",
                subject_id=correction.subject_id,
                domain=DOMAIN,
                object_type="state_fact",
                object_id=new_fact.id,
                action="corrected",
                before=None,
                after=new_fact.to_dict(),
                reason=correction.reason,
                source_observation_id=None,
                actor="user",
                occurred_at=processing_at,
                effective_at=processing_at,
            )
        ]
        for fact in conflicting_facts:
            superseded = replace(fact, status="superseded")
            audits.append(
                StateAudit(
                    id=f"audit:{correction.id}:fact-superseded:{fact.id}",
                    subject_id=fact.subject_id,
                    domain=DOMAIN,
                    object_type="state_fact",
                    object_id=fact.id,
                    action="corrected",
                    before=fact.to_dict(),
                    after=superseded.to_dict(),
                    reason=correction.reason,
                    source_observation_id=None,
                    actor="user",
                    occurred_at=processing_at,
                    effective_at=processing_at,
                )
            )
        for exception in conflicting_exceptions:
            superseded_exception = replace(exception, status="superseded")
            audits.append(
                StateAudit(
                    id=f"audit:{correction.id}:exception-superseded:{exception.id}",
                    subject_id=exception.subject_id,
                    domain=DOMAIN,
                    object_type="state_exception",
                    object_id=exception.id,
                    action="corrected",
                    before=exception.to_dict(),
                    after=superseded_exception.to_dict(),
                    reason=correction.reason,
                    source_observation_id=None,
                    actor="user",
                    occurred_at=processing_at,
                    effective_at=processing_at,
                )
            )
        return ProcessingDecision(
            new_fact=new_fact,
            superseded_fact_ids=tuple(fact.id for fact in conflicting_facts),
            superseded_exception_ids=tuple(
                exception.id for exception in conflicting_exceptions
            ),
            audit_entries=tuple(audits),
        )
