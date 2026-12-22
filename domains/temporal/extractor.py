"""Rule-based orchestration for Temporal Observation extraction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ...core.models import Observation
from .candidates import (
    CandidateDetection,
    CandidateDetector,
    CandidateDetectorProtocol,
)
from .disambiguation import (
    ELIGIBLE_DISAMBIGUATION_REASONS,
    MIN_DISAMBIGUATION_CONFIDENCE,
    DisambiguationDecision,
)
from .models import (
    AWAKE,
    BASELINE_CANDIDATE_REQUESTED,
    DOMAIN,
    EXCEPTION_CREATED,
    SLEEP_STARTED,
    STATE_CORRECTION_OBSERVED,
    WORK_ENDED,
    WORK_STARTED,
    allowed_correction_scopes,
)
from .parser import (
    DeterministicTemporalParser,
    TemporalParseResult,
    TemporalParserProtocol,
)

ExtractionStatus = Literal["matched", "ignored", "ambiguous", "unmatched"]


@dataclass(frozen=True, slots=True)
class TemporalExtractionResult:
    """Explicit extraction outcome for diagnostics and optional disambiguation."""

    status: ExtractionStatus
    reason_code: str
    observation: Observation | None = None
    candidate: CandidateDetection | None = None
    parsed: TemporalParseResult | None = None

    @property
    def requires_disambiguation(self) -> bool:
        """Return whether an optional model classifier may inspect this result."""
        return (
            self.status == "ambiguous"
            and self.reason_code in ELIGIBLE_DISAMBIGUATION_REASONS
        )


class TemporalExtractor:
    """Recall, parse, and convert Temporal expressions into Observations.

    The extractor only builds pending Observations. It does not create or
    mutate Facts, Exceptions, Baselines, or Audits directly.
    """

    def __init__(
        self,
        *,
        detector: CandidateDetectorProtocol | None = None,
        parser: TemporalParserProtocol | None = None,
    ) -> None:
        self._detector = detector or CandidateDetector()
        self._parser = parser or DeterministicTemporalParser()

    def extract(
        self,
        text: str,
        *,
        subject_id: str,
        observation_id: str,
        observed_at: datetime | None = None,
        source_id: str | None = None,
        occurred_at: datetime | None = None,
        idempotency_key: str | None = None,
    ) -> Observation | None:
        """Extract one Observation from a reliably parsed Temporal expression.

        Args:
            text: Raw user message text used only for rule matching.
            subject_id: Subject that produced the message.
            observation_id: Candidate Observation identifier.
            observed_at: Optional observation time; Engine stamps it when absent.
            source_id: Optional stable source or host message identifier.
            occurred_at: Optional time the event occurred.
            idempotency_key: Optional deduplication key.

        Returns:
            A pending Observation, or None for unmatched, ignored, or ambiguous
            expressions.
        """
        return self.extract_result(
            text,
            subject_id=subject_id,
            observation_id=observation_id,
            observed_at=observed_at,
            source_id=source_id,
            occurred_at=occurred_at,
            idempotency_key=idempotency_key,
        ).observation

    def extract_result(
        self,
        text: str,
        *,
        subject_id: str,
        observation_id: str,
        observed_at: datetime | None = None,
        source_id: str | None = None,
        occurred_at: datetime | None = None,
        idempotency_key: str | None = None,
    ) -> TemporalExtractionResult:
        """Return the explicit recall and parse result for one message.

        Args:
            text: Raw user message text used only for rule matching.
            subject_id: Subject that produced the message.
            observation_id: Candidate Observation identifier.
            observed_at: Optional observation time.
            source_id: Optional stable source identifier.
            occurred_at: Optional event time.
            idempotency_key: Optional deduplication key.

        Returns:
            A structured result that distinguishes unmatched, ignored,
            ambiguous, and matched expressions.
        """
        candidate = self._detector.detect(text)
        if candidate is None:
            return TemporalExtractionResult(
                status="unmatched",
                reason_code="no_candidate",
            )

        parsed = self._parser.parse(candidate)
        if parsed.status != "resolved":
            return TemporalExtractionResult(
                status=parsed.status,
                reason_code=parsed.reason_code,
                candidate=candidate,
                parsed=parsed,
            )

        observation = self._build_observation(
            parsed,
            subject_id=subject_id,
            observation_id=observation_id,
            observed_at=observed_at,
            source_id=source_id,
            occurred_at=occurred_at,
            idempotency_key=idempotency_key,
            extraction_method="rule",
            extraction_confidence=parsed.confidence,
        )
        if observation is None:
            return TemporalExtractionResult(
                status="ambiguous",
                reason_code="unsupported_observation_combination",
                candidate=candidate,
                parsed=parsed,
            )
        return TemporalExtractionResult(
            status="matched",
            reason_code=parsed.reason_code,
            observation=observation,
            candidate=candidate,
            parsed=parsed,
        )

    def build_llm_observation(
        self,
        decision: DisambiguationDecision,
        *,
        subject_id: str,
        observation_id: str,
        observed_at: datetime | None = None,
        source_id: str | None = None,
        occurred_at: datetime | None = None,
        idempotency_key: str | None = None,
    ) -> Observation | None:
        """Convert a validated model decision into a low-trust Observation.

        The model returns only fixed intent/scope enums. This method maps them
        through the same allowlist as deterministic rules and never exposes an
        arbitrary Observation payload to the model.

        Args:
            decision: Structured output from an optional LLM disambiguator.
            subject_id: Subject that produced the message.
            observation_id: Candidate Observation identifier.
            observed_at: Optional observation time.
            source_id: Optional stable source identifier.
            occurred_at: Optional event time.
            idempotency_key: Optional deduplication key.

        Returns:
            A pending LLM-labelled Observation, or None when rejected, unsafe,
            low-confidence, or unsupported.
        """
        if decision.status != "resolved":
            return None
        if (
            not isinstance(decision.confidence, float)
            or not MIN_DISAMBIGUATION_CONFIDENCE <= decision.confidence <= 1.0
        ):
            return None
        if decision.intent is None or decision.time_scope is None:
            return None
        parsed = TemporalParseResult(
            status="resolved",
            reason_code=decision.reason_code,
            intent=decision.intent,
            time_scope=decision.time_scope,
            confidence=decision.confidence,
            correction_key=decision.correction_key,
            correction_value=decision.correction_value,
        )
        return self._build_observation(
            parsed,
            subject_id=subject_id,
            observation_id=observation_id,
            observed_at=observed_at,
            source_id=source_id,
            occurred_at=occurred_at,
            idempotency_key=idempotency_key,
            extraction_method="llm",
            extraction_confidence=decision.confidence,
        )

    @staticmethod
    def _build_observation(
        parsed: TemporalParseResult,
        *,
        subject_id: str,
        observation_id: str,
        observed_at: datetime | None,
        source_id: str | None,
        occurred_at: datetime | None,
        idempotency_key: str | None,
        extraction_method: Literal["rule", "llm"],
        extraction_confidence: float,
    ) -> Observation | None:
        spec = TemporalExtractor._observation_spec(parsed)
        if spec is None:
            return None
        observation_type, payload = spec
        return Observation(
            id=observation_id,
            subject_id=subject_id,
            domain=DOMAIN,
            observation_type=observation_type,
            payload=payload,
            source_kind="user_expression",
            observed_at=observed_at,
            source_id=source_id,
            occurred_at=occurred_at,
            extraction_method=extraction_method,
            extraction_confidence=extraction_confidence,
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _observation_spec(
        parsed: TemporalParseResult,
    ) -> tuple[str, dict[str, object]] | None:
        intent = parsed.intent
        scope = parsed.time_scope
        if intent == "sleep_started" and scope == "current":
            return SLEEP_STARTED, {"event": SLEEP_STARTED}
        if intent == "awake" and scope == "current":
            return AWAKE, {"event": AWAKE}
        if intent == "work_started" and scope == "current":
            return WORK_STARTED, {"event": WORK_STARTED}
        if intent == "work_ended" and scope == "current":
            return WORK_ENDED, {"event": WORK_ENDED}
        if intent == "off_local_day" and scope == "local_day":
            return EXCEPTION_CREATED, {
                "exception": {
                    "key": "availability",
                    "value": "off",
                    "kind": "local_day",
                }
            }
        if intent == "overtime_evening" and scope == "evening":
            return EXCEPTION_CREATED, {
                "exception": {
                    "key": "work",
                    "value": "working",
                    "kind": "evening",
                }
            }
        if intent == "baseline_schedule" and scope == "long_term":
            if parsed.baseline_value is None:
                return None
            return BASELINE_CANDIDATE_REQUESTED, {
                "baseline": dict(parsed.baseline_value)
            }
        if intent == "correction" and parsed.correction_key is not None:
            if parsed.correction_value is None:
                return None
            allowed_scopes = allowed_correction_scopes(
                parsed.correction_key,
                parsed.correction_value,
            )
            if allowed_scopes is None or scope not in allowed_scopes:
                return None
            return STATE_CORRECTION_OBSERVED, {
                "correction": {
                    "key": parsed.correction_key,
                    "value": parsed.correction_value,
                    "scope": scope,
                }
            }
        return None
