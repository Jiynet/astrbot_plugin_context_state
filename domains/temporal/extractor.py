"""Deterministic extraction of explicit Temporal phrases."""

from __future__ import annotations

import re
from datetime import datetime

from ...core.models import Observation
from .models import (
    AWAKE,
    BASELINE_CANDIDATE_REQUESTED,
    DOMAIN,
    EXCEPTION_CREATED,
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
_EXCEPTION_PHRASES: dict[str, tuple[str, str, str]] = {
    "今天请假": ("availability", "off", "local_day"),
    "我今天请假": ("availability", "off", "local_day"),
    "今天休息": ("availability", "off", "local_day"),
    "今晚加班": ("work", "working", "evening"),
    "今天加班": ("work", "working", "evening"),
}
_BASELINE_RANGE = re.compile(
    r"^以后(?:改成)?(?:工作日)?(\d{1,2})点(?:到|至|-)(\d{1,2})点上班$"
)
_BASELINE_START = re.compile(r"^以后(?:改成)?(\d{1,2})点上班$")
_BASELINE_NIGHT = re.compile(r"^以后夜班(\d{1,2})点(?:到|至|-)(?:次日)?(\d{1,2})点$")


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
        compact = re.sub(r"\s+", "", normalized)
        observation_type = _PHRASE_TO_EVENT.get(normalized)
        if observation_type is not None:
            payload: dict[str, object] = {"event": observation_type}
        else:
            exception = _EXCEPTION_PHRASES.get(compact)
            if exception is not None:
                key, value, kind = exception
                observation_type = EXCEPTION_CREATED
                payload = {
                    "exception": {
                        "key": key,
                        "value": value,
                        "kind": kind,
                    }
                }
            else:
                baseline = self._extract_baseline(compact)
                if baseline is None:
                    return None
                observation_type = BASELINE_CANDIDATE_REQUESTED
                payload = {"baseline": baseline}

        if observation_type is None:
            return None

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
            extraction_method="rule",
            extraction_confidence=1.0,
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _extract_baseline(text: str) -> dict[str, object] | None:
        night = _BASELINE_NIGHT.fullmatch(text)
        if night is not None:
            start, end = int(night.group(1)), int(night.group(2))
            if not 0 <= start <= 23 or not 0 <= end <= 23 or start == end:
                return None
            return {
                "weekdays": [0, 1, 2, 3, 4],
                "start": f"{start:02d}:00",
                "end": f"{end:02d}:00",
            }

        range_match = _BASELINE_RANGE.fullmatch(text)
        if range_match is not None:
            start, end = int(range_match.group(1)), int(range_match.group(2))
            if not 0 <= start <= 23 or not 0 <= end <= 23 or start == end:
                return None
            return {
                "weekdays": [0, 1, 2, 3, 4],
                "start": f"{start:02d}:00",
                "end": f"{end:02d}:00",
            }

        start_match = _BASELINE_START.fullmatch(text)
        if start_match is not None:
            start = int(start_match.group(1))
            if not 0 <= start < 18:
                return None
            return {
                "weekdays": [0, 1, 2, 3, 4],
                "start": f"{start:02d}:00",
                "end": "18:00",
            }
        return None
