"""Pure Temporal processing from explicit events to Fact changes."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from ...core.models import (
    Observation,
    ProcessingDecision,
    StateAudit,
    StateFact,
)
from .errors import TemporalRuleError
from .models import (
    AWAKE,
    DOMAIN,
    SLEEP_DIMENSION,
    SLEEP_MAX_DURATION,
    SLEEP_STARTED,
    WORK_DIMENSION,
    WORK_ENDED,
    WORK_STARTED,
    end_of_local_day,
    require_timezone,
)


class TemporalDomainProcessor:
    """Translate explicit Temporal Observations into temporary Facts."""

    domain = DOMAIN

    def process(
        self,
        observation: Observation,
        active_facts: list[StateFact],
        *,
        at: datetime,
        timezone: str,
    ) -> ProcessingDecision | None:
        """Build an atomic Fact transition for one Temporal Observation.

        Args:
            observation: Persisted Observation to process.
            active_facts: Active facts currently stored for the subject and domain.
            at: Processing time in UTC.
            timezone: User IANA timezone used for local-day validity.

        Returns:
            A deterministic transition, or None for an unsupported Observation.

        Raises:
            TemporalRuleError: If the timezone or temporal input is invalid.
        """
        if observation.domain != DOMAIN:
            return None
        if observation.observation_type not in {
            SLEEP_STARTED,
            AWAKE,
            WORK_STARTED,
            WORK_ENDED,
        }:
            return None

        require_timezone(timezone)
        event_at = observation.occurred_at or observation.observed_at or at
        if event_at.tzinfo is None or event_at.utcoffset() is None:
            raise TemporalRuleError("Temporal event time must be timezone-aware")
        event_at = event_at.astimezone(UTC)
        processing_at = at.astimezone(UTC)

        relevant = [
            fact
            for fact in active_facts
            if fact.subject_id == observation.subject_id
            and fact.domain == DOMAIN
            and fact.status == "active"
        ]

        dimension, state, supersedes_dimension = self._event_semantics(
            observation.observation_type
        )
        conflicts = sorted(
            (fact for fact in relevant if fact.key == supersedes_dimension),
            key=lambda fact: (fact.created_at, fact.id),
        )

        new_fact: StateFact | None = None
        audits: list[StateAudit] = []
        reason = f"Explicit user event: {observation.observation_type}"

        if state is not None:
            valid_to = (
                event_at + SLEEP_MAX_DURATION
                if observation.observation_type == SLEEP_STARTED
                else end_of_local_day(event_at, timezone)
            )
            new_fact = StateFact(
                id=f"fact:{observation.id}",
                subject_id=observation.subject_id,
                domain=DOMAIN,
                key=dimension,
                value=state,
                source_observation_id=observation.id,
                source_type=observation.source_kind,
                confidence=observation.confidence,
                valid_from=event_at,
                valid_to=valid_to,
                created_at=processing_at,
                status="active",
                created_by="user",
                supersedes_fact_id=conflicts[-1].id if conflicts else None,
            )
            audits.append(
                StateAudit(
                    id=f"audit:{observation.id}:created",
                    subject_id=observation.subject_id,
                    domain=DOMAIN,
                    object_type="state_fact",
                    object_id=new_fact.id,
                    action="created",
                    before=None,
                    after=new_fact.to_dict(),
                    reason=reason,
                    source_observation_id=observation.id,
                    actor="user",
                    occurred_at=processing_at,
                    effective_at=event_at,
                )
            )

        for fact in conflicts:
            superseded = replace(fact, status="superseded")
            audits.append(
                StateAudit(
                    id=f"audit:{observation.id}:superseded:{fact.id}",
                    subject_id=observation.subject_id,
                    domain=DOMAIN,
                    object_type="state_fact",
                    object_id=fact.id,
                    action="superseded",
                    before=fact.to_dict(),
                    after=superseded.to_dict(),
                    reason=reason,
                    source_observation_id=observation.id,
                    actor="user",
                    occurred_at=processing_at,
                    effective_at=event_at,
                )
            )

        return ProcessingDecision(
            new_fact=new_fact,
            superseded_fact_ids=tuple(fact.id for fact in conflicts),
            audit_entries=tuple(audits),
        )

    @staticmethod
    def _event_semantics(
        observation_type: str,
    ) -> tuple[str, str | None, str]:
        if observation_type == SLEEP_STARTED:
            return SLEEP_DIMENSION, "sleeping", SLEEP_DIMENSION
        if observation_type == AWAKE:
            return SLEEP_DIMENSION, "awake", SLEEP_DIMENSION
        if observation_type == WORK_STARTED:
            return WORK_DIMENSION, "working", WORK_DIMENSION
        return WORK_DIMENSION, None, WORK_DIMENSION
