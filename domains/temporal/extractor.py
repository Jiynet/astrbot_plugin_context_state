"""Deterministic extraction of explicit Temporal phrases."""

from __future__ import annotations

from datetime import datetime

from ...core.models import Observation
from .models import (
    AWAKE,
    DOMAIN,
    SLEEP_STARTED,
    WORK_ENDED,
    WORK_STARTED,
)

_PHRASE_TO_EVENT: dict[str, str] = {
    "我睡了": SLEEP_STARTED,
    "我去睡了": SLEEP_STARTED,
    "我要睡了": SLEEP_STARTED,
    "我睡觉了": SLEEP_STARTED,
    "我醒了": AWAKE,
    "我睡醒了": AWAKE,
    "我起床了": AWAKE,
    "我上班了": WORK_STARTED,
    "我开始工作了": WORK_STARTED,
    "我在工作": WORK_STARTED,
    "我下班了": WORK_ENDED,
    "我结束工作了": WORK_ENDED,
    "我工作结束了": WORK_ENDED,
}


class TemporalExtractor:
    """Convert exact, unambiguous user phrases into candidate Observations."""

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
        """Extract one Temporal Observation from an exact user phrase.

        Args:
            text: Raw user message text used only for rule matching.
            subject_id: Subject that produced the message.
            observation_id: Candidate Observation identifier.
            observed_at: Optional observation time; Engine stamps it when absent.
            source_id: Optional stable source or host message identifier.
            occurred_at: Optional time the event occurred.
            idempotency_key: Optional deduplication key.

        Returns:
            A pending Observation candidate, or None for ambiguous/unknown text.
        """
        if not isinstance(text, str):
            return None
        normalized = text.strip().rstrip("。.!！")
        observation_type = _PHRASE_TO_EVENT.get(normalized)
        if observation_type is None:
            return None

        return Observation(
            id=observation_id,
            subject_id=subject_id,
            domain=DOMAIN,
            observation_type=observation_type,
            payload={"event": observation_type},
            source_kind="user_expression",
            observed_at=observed_at,
            source_id=source_id,
            occurred_at=occurred_at,
            extraction_method="rule",
            extraction_confidence=1.0,
            idempotency_key=idempotency_key,
        )
