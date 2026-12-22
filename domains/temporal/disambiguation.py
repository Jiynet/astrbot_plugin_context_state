"""Optional LLM disambiguation contract for unresolved Temporal candidates."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from .parser import TemporalScope

MIN_DISAMBIGUATION_CONFIDENCE = 0.8
MAX_DISAMBIGUATION_TEXT_CHARS = 240
DEFAULT_DISAMBIGUATION_TIMEOUT_SECONDS = 1.0
ELIGIBLE_DISAMBIGUATION_REASONS = frozenset(
    {
        "work_location_ambiguous",
        "rest_ambiguous",
        "work_state_ambiguous",
        "multiple_temporal_claims",
        "affirmative_correction_not_applied",
        "unsupported_temporal_expression",
    }
)

DisambiguationStatus = Literal["resolved", "rejected", "ambiguous"]
DisambiguationIntent = Literal[
    "sleep_started",
    "awake",
    "work_started",
    "work_ended",
    "off_local_day",
    "overtime_evening",
    "correction",
]
CorrectionKey = Literal["sleep", "work", "availability"]
CorrectionValue = Literal["sleeping", "awake", "working", "off"]


@dataclass(frozen=True, slots=True)
class DisambiguationRequest:
    """Minimal candidate context sent to an optional model classifier."""

    text: str
    matched_terms: tuple[str, ...]
    allowed_intents: tuple[DisambiguationIntent, ...]


@dataclass(frozen=True, slots=True)
class DisambiguationDecision:
    """Constrained model output that cannot encode an Observation payload."""

    status: DisambiguationStatus
    confidence: float
    reason_code: str
    intent: DisambiguationIntent | None = None
    time_scope: TemporalScope | None = None
    correction_key: CorrectionKey | None = None
    correction_value: CorrectionValue | None = None


class LLMDisambiguator(Protocol):
    """Optional model-assisted disambiguator with no persistence authority."""

    async def disambiguate(
        self,
        request: DisambiguationRequest,
    ) -> DisambiguationDecision:
        """Classify one unresolved candidate within fixed semantic enums."""
        ...
