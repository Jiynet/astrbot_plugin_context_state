from __future__ import annotations

import json
from pathlib import Path

from data.plugins.astrbot_plugin_context_state.core import Observation
from data.plugins.astrbot_plugin_context_state.domains.temporal import (
    CandidateDetector,
    DeterministicTemporalParser,
    DisambiguationDecision,
    TemporalExtractor,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal.models import (
    AWAKE,
    BASELINE_CANDIDATE_REQUESTED,
    EXCEPTION_CREATED,
    SLEEP_STARTED,
    STATE_CORRECTION_OBSERVED,
    WORK_ENDED,
    WORK_STARTED,
)

BENCHMARK_PATH = Path(__file__).parent / "data" / "temporal_extractor_benchmark.jsonl"
HOLDOUT_PATH = Path(__file__).parent / "data" / "temporal_extractor_holdout.jsonl"


def canonical_outcome(observation: Observation | None) -> str | None:
    if observation is None:
        return None
    if observation.observation_type == SLEEP_STARTED:
        return "sleep_started"
    if observation.observation_type == AWAKE:
        return "awake"
    if observation.observation_type == WORK_STARTED:
        return "work_started"
    if observation.observation_type == WORK_ENDED:
        return "work_ended"
    if observation.observation_type == EXCEPTION_CREATED:
        exception = observation.payload["exception"]
        if exception["key"] == "availability" and exception["value"] == "off":
            return "off_local_day"
        if exception["key"] == "work" and exception["value"] == "working":
            return "overtime_evening"
    if observation.observation_type == BASELINE_CANDIDATE_REQUESTED:
        baseline = observation.payload["baseline"]
        return f"baseline:{baseline['start']}-{baseline['end']}"
    if observation.observation_type == STATE_CORRECTION_OBSERVED:
        correction = observation.payload["correction"]
        return (
            f"correction:{correction['key']}={correction['value']}"
            f"@{correction['scope']}"
        )
    raise AssertionError(f"Unexpected observation type: {observation.observation_type}")


def load_cases(path: Path) -> list[dict[str, str | None]]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def evaluate_cases(path: Path) -> dict[str, object]:
    extractor = TemporalExtractor()
    cases = load_cases(path)
    true_positive = 0
    false_positive = 0
    false_negative = 0
    misclassified = 0
    true_negative = 0
    unmatched = 0
    no_observation = 0
    statuses: dict[str, int] = {}
    ambiguous_reasons: dict[str, int] = {}
    disambiguation_candidates = 0
    errors: list[dict[str, object]] = []

    for index, case in enumerate(cases):
        text = str(case["text"])
        expected = case["expected"]
        result = extractor.extract_result(
            text,
            subject_id="platform:user-1",
            observation_id=f"benchmark-{index}",
        )
        actual = canonical_outcome(result.observation)
        statuses[result.status] = statuses.get(result.status, 0) + 1
        if result.status == "ambiguous":
            ambiguous_reasons[result.reason_code] = (
                ambiguous_reasons.get(result.reason_code, 0) + 1
            )
        if result.requires_disambiguation:
            disambiguation_candidates += 1
        if result.observation is None:
            no_observation += 1
        if result.status == "unmatched":
            unmatched += 1

        if expected is None and actual is None:
            true_negative += 1
            continue
        if expected is None:
            false_positive += 1
            errors.append(
                {
                    "id": case["id"],
                    "kind": "false_positive",
                    "text": text,
                    "actual": actual,
                    "reason": result.reason_code,
                }
            )
            continue
        if actual is None:
            false_negative += 1
            errors.append(
                {
                    "id": case["id"],
                    "kind": "false_negative",
                    "text": text,
                    "expected": expected,
                    "reason": result.reason_code,
                }
            )
            continue
        if actual == expected:
            true_positive += 1
        else:
            misclassified += 1
            errors.append(
                {
                    "id": case["id"],
                    "kind": "misclassified",
                    "text": text,
                    "expected": expected,
                    "actual": actual,
                }
            )

    positive_denominator = true_positive + false_positive + misclassified
    negative_denominator = false_positive + true_negative
    positives = true_positive + false_negative + misclassified
    return {
        "total": len(cases),
        "positives": positives,
        "negatives": negative_denominator,
        "true_positive": true_positive,
        "false_positive": false_positive,
        "false_negative": false_negative,
        "misclassified": misclassified,
        "true_negative": true_negative,
        "precision": (
            true_positive / positive_denominator if positive_denominator else 1.0
        ),
        "recall": true_positive / positives if positives else 1.0,
        "false_positive_rate": (
            false_positive / negative_denominator if negative_denominator else 0.0
        ),
        "unmatched_rate": unmatched / len(cases) if cases else 0.0,
        "no_observation_rate": no_observation / len(cases) if cases else 0.0,
        "statuses": dict(sorted(statuses.items())),
        "ambiguous_reasons": dict(sorted(ambiguous_reasons.items())),
        "disambiguation_candidates": disambiguation_candidates,
        "errors": errors,
    }


def evaluate_benchmark() -> dict[str, object]:
    return evaluate_cases(BENCHMARK_PATH)


def evaluate_holdout() -> dict[str, object]:
    return evaluate_cases(HOLDOUT_PATH)


def test_candidate_detector_and_parser_are_independently_usable():
    detector = CandidateDetector()
    parser = DeterministicTemporalParser()

    plan_candidate = detector.detect("今天太困了，准备休息")
    assert plan_candidate is not None
    assert "leave" in plan_candidate.topics
    plan_result = parser.parse(plan_candidate)
    assert plan_result.status == "ignored"
    assert plan_result.reason_code == "plan_or_hypothesis"

    ambiguous_candidate = detector.detect("今天不去公司了")
    assert ambiguous_candidate is not None
    ambiguous_result = parser.parse(ambiguous_candidate)
    assert ambiguous_result.status == "ambiguous"
    assert ambiguous_result.reason_code == "work_location_ambiguous"
    assert detector.detect("你好") is None


def test_extractor_distinguishes_unmatched_ignored_ambiguous_and_matched():
    extractor = TemporalExtractor()

    unmatched = extractor.extract_result(
        "你好",
        subject_id="platform:user-1",
        observation_id="unmatched",
    )
    ignored = extractor.extract_result(
        "明天应该会去上班",
        subject_id="platform:user-1",
        observation_id="ignored",
    )
    ambiguous = extractor.extract_result(
        "今天不去公司了",
        subject_id="platform:user-1",
        observation_id="ambiguous",
    )
    matched = extractor.extract_result(
        "我之前说今天请假，其实没有",
        subject_id="platform:user-1",
        observation_id="matched",
    )

    assert unmatched.status == "unmatched"
    assert ignored.status == "ignored"
    assert ignored.reason_code == "future_time"
    assert ignored.requires_disambiguation is False
    assert ambiguous.status == "ambiguous"
    assert ambiguous.requires_disambiguation is True
    assert matched.status == "matched"
    assert canonical_outcome(matched.observation) == (
        "correction:availability=off@local_day"
    )


def test_benchmark_quality_baseline():
    metrics = evaluate_benchmark()

    assert metrics["total"] >= 100
    assert metrics["precision"] >= 0.97
    assert metrics["recall"] >= 0.95
    assert metrics["false_positive_rate"] <= 0.03
    assert metrics["errors"] == []


def test_holdout_acceptance_baseline():
    metrics = evaluate_holdout()

    assert 100 <= metrics["total"] <= 150
    assert metrics["positives"] >= 40
    assert metrics["negatives"] >= 70
    assert metrics["precision"] >= 0.98
    assert metrics["recall"] >= 0.90
    assert metrics["false_positive_rate"] <= 0.02
    assert sum(metrics["ambiguous_reasons"].values()) == metrics["statuses"].get(
        "ambiguous",
        0,
    )


def test_llm_disambiguation_output_cannot_bypass_observation_allowlist():
    extractor = TemporalExtractor()
    valid = extractor.build_llm_observation(
        DisambiguationDecision(
            status="resolved",
            confidence=0.91,
            reason_code="model_resolved",
            intent="sleep_started",
            time_scope="current",
        ),
        subject_id="platform:user-1",
        observation_id="llm-valid",
    )
    low_confidence = extractor.build_llm_observation(
        DisambiguationDecision(
            status="resolved",
            confidence=0.6,
            reason_code="low_confidence",
            intent="sleep_started",
            time_scope="current",
        ),
        subject_id="platform:user-1",
        observation_id="llm-low",
    )
    invalid_target = extractor.build_llm_observation(
        DisambiguationDecision(
            status="resolved",
            confidence=0.95,
            reason_code="invalid_target",
            intent="correction",
            time_scope="current",
            correction_key="availability",  # type: ignore[arg-type]
            correction_value="working",  # type: ignore[arg-type]
        ),
        subject_id="platform:user-1",
        observation_id="llm-invalid",
    )
    baseline_attempt = extractor.build_llm_observation(
        DisambiguationDecision(
            status="resolved",
            confidence=0.99,
            reason_code="baseline_not_allowed",
            intent="baseline_schedule",  # type: ignore[arg-type]
            time_scope="long_term",
        ),
        subject_id="platform:user-1",
        observation_id="llm-baseline",
    )

    assert valid is not None
    assert valid.extraction_method == "llm"
    assert valid.observation_type == SLEEP_STARTED
    assert low_confidence is None
    assert invalid_target is None
    assert baseline_attempt is None
