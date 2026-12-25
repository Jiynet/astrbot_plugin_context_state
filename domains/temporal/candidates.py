"""Lightweight candidate recall for Temporal user expressions."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Protocol

_TOPIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "correction",
        re.compile(
            r"之前说|刚才说|此前说|前面说|说错|撤回|收回|"
            r"取消(?:刚才|之前)?(?:的)?|其实(?:没有|没|不是|并不)"
        ),
    ),
    ("baseline", re.compile(r"以后.*(?:上班|夜班)")),
    ("sleep", re.compile(r"睡")),
    ("wake", re.compile(r"醒|起床|起来")),
    ("overtime", re.compile(r"加班")),
    ("work_end", re.compile(r"下班|收工|工作结束|结束工作")),
    (
        "leave",
        re.compile(
            r"请假|请.{0,4}假|休.{0,2}假|调休|休假|休息|"
            r"不上班|不用上班|不去公司"
        ),
    ),
    ("work", re.compile(r"上班|工作|开工|办公|公司")),
)


def normalize_temporal_text(text: str) -> str:
    """Normalize width and whitespace without retaining raw chat text."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).strip())


@dataclass(frozen=True, slots=True)
class CandidateDetection:
    """Recall result passed to a deterministic or optional LLM parser."""

    normalized_text: str
    topics: tuple[str, ...]
    matched_terms: tuple[str, ...]


class CandidateDetectorProtocol(Protocol):
    """Replaceable candidate recall stage."""

    def detect(self, text: str) -> CandidateDetection | None:
        """Return a Temporal candidate or None for unrelated text."""
        ...


class CandidateDetector:
    """Recall broad Temporal candidates using terms and phrase combinations."""

    def detect(self, text: str) -> CandidateDetection | None:
        """Detect candidate topics without deciding their truth or intent.

        Args:
            text: Raw user message text.

        Returns:
            A candidate with matched topics and terms, or None.
        """
        if not isinstance(text, str):
            return None
        normalized = normalize_temporal_text(text)
        if not normalized:
            return None

        topics: list[str] = []
        matched_terms: list[str] = []
        for topic, pattern in _TOPIC_PATTERNS:
            matches = tuple(dict.fromkeys(pattern.findall(normalized)))
            if not matches:
                continue
            topics.append(topic)
            matched_terms.extend(
                match if isinstance(match, str) else normalized for match in matches
            )

        if not topics:
            return None
        return CandidateDetection(
            normalized_text=normalized,
            topics=tuple(topics),
            matched_terms=tuple(dict.fromkeys(matched_terms)),
        )
