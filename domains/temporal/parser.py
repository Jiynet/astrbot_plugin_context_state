"""Deterministic semantic parsing for recalled Temporal candidates."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Protocol

from .candidates import CandidateDetection

TemporalParseStatus = Literal["resolved", "ignored", "ambiguous"]
TemporalIntent = Literal[
    "sleep_started",
    "awake",
    "work_started",
    "work_ended",
    "off_local_day",
    "overtime_evening",
    "baseline_schedule",
    "correction",
]
TemporalScope = Literal["current", "local_day", "evening", "long_term"]

_BASELINE_RANGE = re.compile(
    r"^以后(?:改成)?(?:工作日)?(\d{1,2})点(?:到|至|-)(\d{1,2})点上班$"
)
_BASELINE_START = re.compile(r"^以后(?:改成)?(\d{1,2})点上班$")
_BASELINE_NIGHT = re.compile(r"^以后夜班(\d{1,2})点(?:到|至|-)(?:次日)?(\d{1,2})点$")

_CLAUSE_RE = re.compile(r"[^,，。.!！?？;；\n]+[?？]?")
_QUESTION_RE = re.compile(
    r"\?|吗|是否|是不是|会不会|有没有|能不能|要不要|该不该|"
    r"几点|什么时候|什么|哪里|谁|上不上班|加不加班|睡不睡|醒没醒|"
    r"请不请假|了没$|没睡$"
)
_THIRD_PARTY_RE = re.compile(
    r"他们|她们|朋友|同事|家人|对象|老婆|老公|爸爸|妈妈|孩子|"
    r"老板|室友|别人|有人|我妈|我爸|他|她"
)
_PAST_RE = re.compile(r"昨天|前天|昨晚|上周|上礼拜|上个月|以前|曾经|刚才|之前|今天早上")
_FUTURE_RE = re.compile(
    r"明天|后天|明晚|下周|下礼拜|下个月|待会|等会|一会儿|"
    r"稍后|过几天|过会儿|回头|晚点|晚一点"
)
_PLAN_OR_HYPOTHESIS_RE = re.compile(
    r"打算|计划|准备|希望|想|应该|可能|也许|或许|估计|大概|"
    r"不一定|如果|要是|假如|假设|万一|考虑|争取|尽量|需要|需|得|该|"
    r"然后|"
    r"差一点|差点|快(?:要)?"
)
_NEGATION_RE = re.compile(r"没|没有|不|未|别|甭|并非|不是")

_SCHEDULED_OVERTIME_RE = re.compile(
    r"^(?:我)?(?:今天|今晚|今天晚上)(?:晚上)?"
    r"(?:临时|又|还|要|得|需要|去公司|去|留下来|通宵)*"
    r"加班(?:到.+)?(?:了)?$"
)

_OFF_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^(?:(?:我)?今天|今天(?:我)?)(?:要|就)?"
        r"(?:请假|休假|请(?:病假|事假|年假)|休(?:病假|事假|年假))"
        r"(?:一天|半天)?(?:在家休息)?(?:一天|半天)?了?$",
        r"^(?:(?:我)?今天|今天(?:我)?)"
        r"请(?:了)?(?:一天|半天)(?:假|病假|事假|年假)$",
        r"^(?:(?:我)?今天|今天(?:我)?)"
        r"(?:休息|调休|在家休息|在家休病假)(?:一天|半天)?了?$",
        r"^(?:我)?今天(?:就)?不(?:用)?(?:去)?上班(?:了)?$",
        r"^(?:我)?(?:请假|调休|休假)了$",
        r"^(?:我)?请(?:了)?(?:一天|半天)(?:假|病假|事假|年假)$",
    )
)
_AMBIGUOUS_WORK_LOCATION_RE = re.compile(r"(?:今天|现在)?(?:我)?(?:不|没)去公司(?:了)?")

_SLEEP_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^(?:我)?(?:现在|已经|刚刚?|今天|今晚|先)?"
        r"(?:要|去|上床|躺下|回房|关灯|熄灯)?(?:就)?"
        r"(?:睡觉|睡下|睡着|睡)了$",
        r"^(?:今晚|今天|现在)(?:我)?(?:要|去)?睡了$",
        r"^(?:我)?(?:现在|已经|刚刚?|先)(?:要|去|上床)?睡$",
    )
)
_WAKE_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^(?:我)?(?:现在|已经|刚刚?|今天|早上|今早)?"
        r"(?:睡醒|醒过来|醒来|醒|起床|起来)了$",
        r"^(?:我)?(?:已经|刚刚?)"
        r"(?:睡醒|醒过来|醒来|醒|起床|起来)$",
    )
)
_WORK_END_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^(?:我)?(?:现在|已经|刚刚?|今天|先)?"
        r"(?:提前)?(?:下班|收工)(?:到家|回家)?了$",
        r"^(?:我)?(?:现在|已经|刚刚?|今天|先)?"
        r"(?:结束工作|工作结束)了$",
        r"^(?:我)?(?:现在|已经|刚刚?|今天|先)?"
        r"工作(?:终于|总算)?结束了$",
        r"^(?:我)?(?:现在|已经|刚刚?|先)(?:提前)?"
        r"(?:下班|收工)(?:到家|回家)?$",
    )
)
_WORK_START_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^(?:我)?(?:现在|已经|刚刚?|今天|今早|早上|上午)?"
        r"(?:打卡)?(?:到公司打卡|开始工作|开始上班|上班|工作|开工|到公司)了$",
        r"^(?:现在|已经|今天|今早)(?:我)?(?:打卡)?"
        r"(?:开始工作|开始上班|上班|工作|开工|到公司|到公司打卡)了$",
        r"^(?:我)?(?:现在|已经|刚刚?|今天|今早)?"
        r"(?:开始工作|开始上班|开工|到公司|到公司打卡)$",
        r"^(?:我)?(?:现在|已经|今天|刚刚?)?"
        r"(?:正在|在)(?:公司)?(?:上班|工作)$",
    )
)

_RETRACTION_RE = re.compile(
    r"之前说.{0,40}(?:其实)?(?:没有|没|不是|并不|不对|错了)"
    r"|刚才说.{0,40}(?:其实)?(?:没有|没|不是|并不|不对|错了)"
    r"|此前说.{0,40}(?:没有|没|不是|并不|不对|错了)"
    r"|说错了|撤回|收回|其实(?:没有|没|不是|并不)"
)
_AFFIRMATIVE_CORRECTION_RE = re.compile(
    r"(?:其实|实际|事实上)(?:还|正在|在|确实|有).{0,8}"
    r"(?:上班|工作|睡觉|睡|醒)"
)
_OVERTIME_CANCEL_RE = re.compile(
    r"(?:今晚|今天|今天晚上)?不(?:用|需要)?(?:去)?加班了"
    r"|(?:撤回|取消|收回).{0,8}加班"
    r"|(?:今晚|今天)?(?:的)?加班(?:的事)?(?:我)?(?:取消|撤回|收回)了?"
)
_LEAVE_CANCEL_RE = re.compile(
    r"(?:今天)?不请假了"
    r"|(?:撤回|取消|收回).{0,8}(?:请假|休假|休息)"
    r"|(?:今天)?(?:的)?(?:请假|休假|休息)(?:的事)?"
    r"(?:我)?(?:取消|撤回|收回)了?"
)


@dataclass(frozen=True, slots=True)
class TemporalParseResult:
    """Structured parser outcome before an Observation is constructed."""

    status: TemporalParseStatus
    reason_code: str
    intent: TemporalIntent | None = None
    time_scope: TemporalScope | None = None
    confidence: float = 0.0
    baseline_value: dict[str, object] | None = None
    correction_key: str | None = None
    correction_value: str | None = None


class TemporalParserProtocol(Protocol):
    """Replaceable deterministic or model-assisted semantic parser."""

    def parse(self, candidate: CandidateDetection) -> TemporalParseResult:
        """Resolve one candidate into a constrained semantic outcome."""
        ...


class DeterministicTemporalParser:
    """Parse intent, polarity, time scope, and corrections without an LLM."""

    def parse(self, candidate: CandidateDetection) -> TemporalParseResult:
        """Parse a recalled candidate.

        Args:
            candidate: Candidate returned by the recall stage.

        Returns:
            A resolved, ignored, or ambiguous semantic outcome.
        """
        text = candidate.normalized_text
        if not text:
            return self._ignored("empty_text")
        if self._is_question(text):
            return self._ignored("question")

        third_party = self._is_third_party(text)
        if "baseline" in candidate.topics:
            if third_party:
                return self._ignored("third_party")
            return self._parse_baseline(text)

        correction = None if third_party else self._parse_correction(text)
        if correction is not None:
            return correction

        resolved: list[TemporalParseResult] = []
        ignored: list[TemporalParseResult] = []
        ambiguous: list[TemporalParseResult] = []
        clause_outcomes: list[tuple[str, TemporalParseResult]] = []
        for clause in self._split_clauses(text):
            outcome = self._parse_clause(clause)
            clause_outcomes.append((clause, outcome))
            if outcome.status == "resolved":
                resolved.append(outcome)
            elif outcome.status == "ambiguous":
                ambiguous.append(outcome)
            elif outcome.reason_code != "not_temporal_clause":
                ignored.append(outcome)

        unique_resolved = self._deduplicate(resolved)
        if len(unique_resolved) == 1:
            if self._has_conflicting_work_directive(
                clause_outcomes,
                unique_resolved[0],
            ):
                return self._ambiguous(
                    "mixed_temporal_instructions",
                    confidence=0.4,
                )
            return unique_resolved[0]
        if len(unique_resolved) > 1:
            return self._ambiguous("multiple_temporal_claims", confidence=0.4)
        if ambiguous:
            return ambiguous[0]
        if ignored:
            return max(ignored, key=self._ignore_priority)
        return self._ambiguous("unsupported_temporal_expression", confidence=0.3)

    @staticmethod
    def _parse_baseline(text: str) -> TemporalParseResult:
        compact = text.rstrip("。.!！?？")
        night = _BASELINE_NIGHT.fullmatch(compact)
        if night is not None:
            start, end = int(night.group(1)), int(night.group(2))
            if not 0 <= start <= 23 or not 0 <= end <= 23 or start == end:
                return DeterministicTemporalParser._ambiguous("invalid_baseline")
            return DeterministicTemporalParser._resolved(
                "baseline_schedule",
                "long_term",
                baseline_value={
                    "weekdays": [0, 1, 2, 3, 4],
                    "start": f"{start:02d}:00",
                    "end": f"{end:02d}:00",
                },
            )

        range_match = _BASELINE_RANGE.fullmatch(compact)
        if range_match is not None:
            start, end = int(range_match.group(1)), int(range_match.group(2))
            if not 0 <= start <= 23 or not 0 <= end <= 23 or start == end:
                return DeterministicTemporalParser._ambiguous("invalid_baseline")
            return DeterministicTemporalParser._resolved(
                "baseline_schedule",
                "long_term",
                baseline_value={
                    "weekdays": [0, 1, 2, 3, 4],
                    "start": f"{start:02d}:00",
                    "end": f"{end:02d}:00",
                },
            )

        start_match = _BASELINE_START.fullmatch(compact)
        if start_match is not None:
            start = int(start_match.group(1))
            if not 0 <= start < 18:
                return DeterministicTemporalParser._ambiguous("invalid_baseline")
            return DeterministicTemporalParser._resolved(
                "baseline_schedule",
                "long_term",
                baseline_value={
                    "weekdays": [0, 1, 2, 3, 4],
                    "start": f"{start:02d}:00",
                    "end": "18:00",
                },
            )

        return DeterministicTemporalParser._ambiguous("unsupported_baseline_expression")

    @classmethod
    def _parse_correction(cls, text: str) -> TemporalParseResult | None:
        overtime_cancel = bool(_OVERTIME_CANCEL_RE.search(text))
        leave_cancel = bool(_LEAVE_CANCEL_RE.search(text))
        retraction = bool(_RETRACTION_RE.search(text))
        if not (overtime_cancel or leave_cancel or retraction):
            return None

        if _AFFIRMATIVE_CORRECTION_RE.search(text):
            return cls._ambiguous("affirmative_correction_not_applied", confidence=0.4)

        recall = bool(
            re.search(r"之前说|刚才说|此前说|前面说|说错了|撤回|收回|其实", text)
        )
        if not recall and (_FUTURE_RE.search(text) or _PAST_RE.search(text)):
            return cls._ignored("correction_outside_current_scope")

        if "加班" in text and (overtime_cancel or retraction):
            correction_scope = (
                "evening"
                if any(
                    marker in text
                    for marker in ("今晚", "撤回", "取消", "收回", "不加班了")
                )
                else "current"
            )
            return cls._resolved(
                "correction",
                correction_scope,
                correction_key="work",
                correction_value="working",
            )
        if any(term in text for term in ("请假", "休假", "休息", "不上班")) and (
            leave_cancel or retraction
        ):
            return cls._resolved(
                "correction",
                "local_day",
                correction_key="availability",
                correction_value="off",
            )
        if retraction and "睡" in text:
            target = "awake" if "醒" in text else "sleeping"
            return cls._resolved(
                "correction",
                "current",
                correction_key="sleep",
                correction_value=target,
            )
        if retraction and "醒" in text:
            return cls._resolved(
                "correction",
                "current",
                correction_key="sleep",
                correction_value="awake",
            )
        if retraction and any(term in text for term in ("上班", "工作", "公司")):
            return cls._resolved(
                "correction",
                "current",
                correction_key="work",
                correction_value="working",
            )
        return cls._ambiguous("correction_target_unknown", confidence=0.4)

    def _parse_clause(self, raw_clause: str) -> TemporalParseResult:
        clause = raw_clause.strip().rstrip("。.!！?？")
        if not clause:
            return self._ignored("empty_clause")
        if self._is_question(clause):
            return self._ignored("question")
        if self._is_third_party(clause):
            return self._ignored("third_party")
        if _PAST_RE.search(clause):
            return self._ignored("past_time")
        if _FUTURE_RE.search(clause):
            return self._ignored("future_time")

        action_clause = self._normalize_action_tail(clause)
        scheduled_overtime = _SCHEDULED_OVERTIME_RE.fullmatch(action_clause)
        if _PLAN_OR_HYPOTHESIS_RE.search(clause) and scheduled_overtime is None:
            return self._ignored("plan_or_hypothesis")

        if scheduled_overtime is not None:
            return self._resolved("overtime_evening", "evening")

        if any(pattern.fullmatch(action_clause) for pattern in _OFF_PATTERNS):
            return self._resolved("off_local_day", "local_day")

        if _AMBIGUOUS_WORK_LOCATION_RE.fullmatch(action_clause):
            return self._ambiguous(
                "work_location_ambiguous",
                confidence=0.45,
            )

        if _NEGATION_RE.search(clause):
            return self._ignored("negation")

        if any(pattern.fullmatch(action_clause) for pattern in _WORK_END_PATTERNS):
            return self._resolved("work_ended", "current")
        if any(pattern.fullmatch(action_clause) for pattern in _WORK_START_PATTERNS):
            return self._resolved("work_started", "current")
        if any(pattern.fullmatch(action_clause) for pattern in _WAKE_PATTERNS):
            return self._resolved("awake", "current")
        if any(pattern.fullmatch(action_clause) for pattern in _SLEEP_PATTERNS):
            return self._resolved("sleep_started", "current")

        if "休息" in clause:
            return self._ambiguous("rest_ambiguous", confidence=0.45)
        if "公司" in clause or "班" in clause or "工作" in clause or "办公" in clause:
            return self._ambiguous("work_state_ambiguous", confidence=0.35)
        return self._ignored("not_temporal_clause")

    @staticmethod
    def _split_clauses(text: str) -> tuple[str, ...]:
        clauses = tuple(
            match.group(0).strip()
            for match in _CLAUSE_RE.finditer(text)
            if match.group(0).strip()
        )
        return clauses or (text,)

    @staticmethod
    def _is_question(text: str) -> bool:
        return bool(_QUESTION_RE.search(text.rstrip("。.!！")))

    @staticmethod
    def _is_third_party(text: str) -> bool:
        sanitized = text.replace("其他", "")
        return bool(_THIRD_PARTY_RE.search(sanitized))

    @staticmethod
    def _normalize_action_tail(clause: str) -> str:
        return re.sub(r"(?:啦|咯|喽)$", "了", clause)

    @staticmethod
    def _has_conflicting_work_directive(
        clause_outcomes: list[tuple[str, TemporalParseResult]],
        resolved: TemporalParseResult,
    ) -> bool:
        if resolved.intent != "work_ended":
            return False
        directive = re.compile(r"(?:让我|叫我|通知我|要求我).{0,12}(?:加班|上班|工作)")
        return any(
            outcome.reason_code == "third_party" and directive.search(clause)
            for clause, outcome in clause_outcomes
        )

    @staticmethod
    def _deduplicate(
        results: list[TemporalParseResult],
    ) -> list[TemporalParseResult]:
        unique: dict[tuple[object, ...], TemporalParseResult] = {}
        for result in results:
            key = (
                result.intent,
                result.time_scope,
                result.correction_key,
                result.correction_value,
                repr(result.baseline_value),
            )
            unique.setdefault(key, result)
        return list(unique.values())

    @staticmethod
    def _ignore_priority(result: TemporalParseResult) -> int:
        priorities = {
            "question": 100,
            "third_party": 90,
            "past_time": 85,
            "future_time": 80,
            "plan_or_hypothesis": 75,
            "negation": 70,
            "rest_ambiguous": 20,
        }
        return priorities.get(result.reason_code, 0)

    @staticmethod
    def _resolved(
        intent: TemporalIntent,
        time_scope: TemporalScope,
        *,
        confidence: float = 0.95,
        baseline_value: dict[str, object] | None = None,
        correction_key: str | None = None,
        correction_value: str | None = None,
    ) -> TemporalParseResult:
        return TemporalParseResult(
            status="resolved",
            reason_code="resolved",
            intent=intent,
            time_scope=time_scope,
            confidence=confidence,
            baseline_value=baseline_value,
            correction_key=correction_key,
            correction_value=correction_value,
        )

    @staticmethod
    def _ignored(reason_code: str) -> TemporalParseResult:
        return TemporalParseResult(status="ignored", reason_code=reason_code)

    @staticmethod
    def _ambiguous(
        reason_code: str,
        *,
        confidence: float = 0.35,
    ) -> TemporalParseResult:
        return TemporalParseResult(
            status="ambiguous",
            reason_code=reason_code,
            confidence=confidence,
        )
