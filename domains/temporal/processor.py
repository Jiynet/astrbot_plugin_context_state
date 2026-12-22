"""Pure Temporal processing from explicit events to Fact changes."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from ...core.models import (
    BaselineChangeCandidate,
    Observation,
    ProcessingDecision,
    StateAudit,
    StateException,
    StateFact,
)
from .errors import TemporalRuleError
from .models import (
    AWAKE,
    BASELINE_CANDIDATE_REQUESTED,
    DOMAIN,
    EXCEPTION_CREATED,
    SLEEP_DIMENSION,
    SLEEP_MAX_DURATION,
    SLEEP_STARTED,
    STATE_CORRECTION_OBSERVED,
    WORK_DIMENSION,
    WORK_ENDED,
    WORK_STARTED,
    allowed_correction_scopes,
    require_timezone,
)
from .policies import evening_bounds, local_day_bounds


class TemporalDomainProcessor:
    """Translate explicit Temporal Observations into temporary Facts."""

    domain = DOMAIN

    def process(
        self,
        observation: Observation,
        active_facts: list[StateFact],
        *,
        active_exceptions: list[StateException] | None = None,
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
            EXCEPTION_CREATED,
            BASELINE_CANDIDATE_REQUESTED,
            STATE_CORRECTION_OBSERVED,
        }:
            return None

        require_timezone(timezone)
        event_at = observation.occurred_at or observation.observed_at or at
        if event_at.tzinfo is None or event_at.utcoffset() is None:
            raise TemporalRuleError("Temporal event time must be timezone-aware")
        event_at = event_at.astimezone(UTC)
        processing_at = at.astimezone(UTC)

        if observation.observation_type == EXCEPTION_CREATED:
            return self._process_exception(
                observation,
                event_at=event_at,
                processing_at=processing_at,
                timezone=timezone,
            )
        if observation.observation_type == BASELINE_CANDIDATE_REQUESTED:
            return self._process_baseline_candidate(
                observation,
                processing_at=processing_at,
                timezone=timezone,
            )
        if observation.observation_type == STATE_CORRECTION_OBSERVED:
            return self._process_observed_correction(
                observation,
                active_facts,
                active_exceptions or [],
                event_at=event_at,
                processing_at=processing_at,
                timezone=timezone,
            )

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
                else local_day_bounds(event_at, timezone)[1]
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
                expiration_basis="default_ttl",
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
    def _process_exception(
        observation: Observation,
        *,
        event_at: datetime,
        processing_at: datetime,
        timezone: str,
    ) -> ProcessingDecision:
        exception_data = observation.payload.get("exception")
        if not isinstance(exception_data, dict):
            raise TemporalRuleError("Exception observation payload is invalid")
        key = exception_data.get("key")
        value = exception_data.get("value")
        kind = exception_data.get("kind")
        if not isinstance(key, str) or not isinstance(value, str):
            raise TemporalRuleError("Exception key and value must be strings")
        if kind == "local_day":
            valid_from, valid_to = local_day_bounds(event_at, timezone)
        elif kind == "evening":
            valid_from, valid_to = evening_bounds(event_at, timezone)
        else:
            raise TemporalRuleError("Unsupported Temporal exception kind")
        exception = StateException(
            id=f"exception:{observation.id}",
            subject_id=observation.subject_id,
            domain=DOMAIN,
            key=key,
            value=value,
            valid_from=valid_from,
            valid_to=valid_to,
            status="active",
            source_observation_id=observation.id,
            created_at=processing_at,
        )
        audit = StateAudit(
            id=f"audit:{observation.id}:exception-created",
            subject_id=observation.subject_id,
            domain=DOMAIN,
            object_type="state_exception",
            object_id=exception.id,
            action="created",
            before=None,
            after=exception.to_dict(),
            reason=f"Explicit user exception: {key}={value}",
            source_observation_id=observation.id,
            actor="user",
            occurred_at=processing_at,
            effective_at=valid_from,
        )
        return ProcessingDecision(
            new_exception=exception,
            audit_entries=(audit,),
        )

    @staticmethod
    def _process_observed_correction(
        observation: Observation,
        active_facts: list[StateFact],
        active_exceptions: list[StateException],
        *,
        event_at: datetime,
        processing_at: datetime,
        timezone: str,
    ) -> ProcessingDecision:
        correction_data = observation.payload.get("correction")
        if not isinstance(correction_data, dict):
            raise TemporalRuleError("Correction observation payload is invalid")
        key = correction_data.get("key")
        value = correction_data.get("value")
        scope = correction_data.get("scope")
        if not isinstance(key, str) or not isinstance(value, str):
            raise TemporalRuleError(
                "Correction observation key and value must be strings"
            )
        valid_scopes = allowed_correction_scopes(key, value)
        if (
            not isinstance(scope, str)
            or valid_scopes is None
            or scope not in valid_scopes
        ):
            raise TemporalRuleError("Unsupported Temporal correction target or scope")

        if scope == "local_day":
            window_start, window_end = local_day_bounds(event_at, timezone)
        elif scope == "evening":
            window_start, window_end = evening_bounds(event_at, timezone)
        else:
            window_start = event_at
            window_end = event_at

        matching_facts = sorted(
            (
                fact
                for fact in active_facts
                if fact.subject_id == observation.subject_id
                and fact.domain == DOMAIN
                and fact.status == "active"
                and fact.key == key
                and fact.value == value
                and TemporalDomainProcessor._matches_scope(
                    fact.valid_from,
                    fact.valid_to,
                    window_start,
                    window_end,
                )
            ),
            key=lambda fact: (fact.created_at, fact.id),
        )
        matching_exceptions = sorted(
            (
                exception
                for exception in active_exceptions
                if exception.subject_id == observation.subject_id
                and exception.domain == DOMAIN
                and exception.status == "active"
                and exception.key == key
                and exception.value == value
                and TemporalDomainProcessor._matches_scope(
                    exception.valid_from,
                    exception.valid_to,
                    window_start,
                    window_end,
                )
            ),
            key=lambda exception: (exception.created_at, exception.id),
        )

        reason = f"Explicit user correction retracts {key}={value} ({scope})"
        audits: list[StateAudit] = []
        for fact in matching_facts:
            superseded = replace(fact, status="superseded")
            audits.append(
                StateAudit(
                    id=f"audit:{observation.id}:fact-corrected:{fact.id}",
                    subject_id=fact.subject_id,
                    domain=DOMAIN,
                    object_type="state_fact",
                    object_id=fact.id,
                    action="corrected",
                    before=fact.to_dict(),
                    after=superseded.to_dict(),
                    reason=reason,
                    source_observation_id=observation.id,
                    actor="user",
                    occurred_at=processing_at,
                    effective_at=event_at,
                )
            )
        for exception in matching_exceptions:
            superseded_exception = replace(exception, status="superseded")
            audits.append(
                StateAudit(
                    id=f"audit:{observation.id}:exception-corrected:{exception.id}",
                    subject_id=exception.subject_id,
                    domain=DOMAIN,
                    object_type="state_exception",
                    object_id=exception.id,
                    action="corrected",
                    before=exception.to_dict(),
                    after=superseded_exception.to_dict(),
                    reason=reason,
                    source_observation_id=observation.id,
                    actor="user",
                    occurred_at=processing_at,
                    effective_at=event_at,
                )
            )

        return ProcessingDecision(
            superseded_fact_ids=tuple(fact.id for fact in matching_facts),
            superseded_exception_ids=tuple(
                exception.id for exception in matching_exceptions
            ),
            audit_entries=tuple(audits),
        )

    @staticmethod
    def _matches_scope(
        valid_from: datetime,
        valid_to: datetime | None,
        window_start: datetime,
        window_end: datetime,
    ) -> bool:
        if window_start == window_end:
            return valid_from <= window_start and (
                valid_to is None or window_start < valid_to
            )
        return valid_from < window_end and (valid_to is None or valid_to > window_start)

    @staticmethod
    def _process_baseline_candidate(
        observation: Observation,
        *,
        processing_at: datetime,
        timezone: str,
    ) -> ProcessingDecision:
        proposed = observation.payload.get("baseline")
        if not isinstance(proposed, dict):
            raise TemporalRuleError("Baseline candidate payload is invalid")
        candidate = BaselineChangeCandidate(
            id=f"candidate:{observation.id}",
            subject_id=observation.subject_id,
            domain=DOMAIN,
            proposed_value=dict(proposed),
            timezone=timezone,
            proposed_valid_from=processing_at,
            generated_at=processing_at,
            evidence_ids=(observation.id,),
            algorithm_version="rule-v1",
            status="pending",
        )
        audit = StateAudit(
            id=f"audit:{observation.id}:candidate-created",
            subject_id=observation.subject_id,
            domain=DOMAIN,
            object_type="baseline_candidate",
            object_id=candidate.id,
            action="created",
            before=None,
            after=candidate.to_dict(),
            reason="Explicit user request to change long-term Baseline",
            source_observation_id=observation.id,
            actor="user",
            occurred_at=processing_at,
            effective_at=candidate.proposed_valid_from,
        )
        return ProcessingDecision(
            baseline_candidate=candidate,
            audit_entries=(audit,),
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
