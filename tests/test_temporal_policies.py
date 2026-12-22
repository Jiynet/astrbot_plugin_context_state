from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from data.plugins.astrbot_plugin_context_state.core import (
    StateBaseline,
    StateException,
    StateFact,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal import (
    TemporalResolver,
    TemporalRuleError,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal.models import DOMAIN
from data.plugins.astrbot_plugin_context_state.domains.temporal.policies import (
    local_time_to_utc,
)


def baseline(
    *,
    start: str,
    end: str,
    weekdays: list[int] | None = None,
    timezone: str = "Asia/Shanghai",
) -> StateBaseline:
    return StateBaseline(
        id="baseline-1",
        subject_id="platform:user-1",
        domain=DOMAIN,
        value={
            "weekdays": weekdays or [0, 1, 2, 3, 4],
            "start": start,
            "end": end,
        },
        timezone=timezone,
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        valid_to=None,
        version=1,
        status="active",
        source_observation_ids=("obs-baseline",),
        confirmed_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_night_shift_baseline_crosses_local_midnight():
    resolver = TemporalResolver()
    schedule = baseline(start="22:00", end="06:00")

    during_shift = await resolver.resolve(
        "platform:user-1",
        datetime(2026, 12, 21, 21, 30, tzinfo=UTC),
        [],
        timezone="Asia/Shanghai",
        baselines=[schedule],
    )
    after_shift = await resolver.resolve(
        "platform:user-1",
        datetime(2026, 12, 21, 22, 0, tzinfo=UTC),
        [],
        timezone="Asia/Shanghai",
        baselines=[schedule],
    )

    assert during_shift.state == "scheduled_work"
    assert during_shift.basis == "baseline"
    assert during_shift.attributes == {"work": "scheduled"}
    assert during_shift.claims[0].assertion_kind == "expected"
    assert during_shift.claims[0].expiration_basis == "baseline_schedule"
    assert during_shift.valid_until == datetime(2026, 12, 21, 22, 0, tzinfo=UTC)
    assert after_shift.state == "unknown"


def test_local_time_policy_handles_dst_gap_and_fold():
    with pytest.raises(TemporalRuleError, match="does not exist"):
        local_time_to_utc(
            date(2026, 3, 8),
            2,
            30,
            "America/New_York",
        )

    first = local_time_to_utc(
        date(2026, 11, 1),
        1,
        30,
        "America/New_York",
        fold=0,
    )
    second = local_time_to_utc(
        date(2026, 11, 1),
        1,
        30,
        "America/New_York",
        fold=1,
    )
    assert first == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert second == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    assert second - first == timedelta(hours=1)


@pytest.mark.asyncio
async def test_dst_nonexistent_baseline_boundary_returns_uncertain_unknown():
    resolver = TemporalResolver()
    schedule = baseline(
        start="02:30",
        end="04:00",
        weekdays=[6],
        timezone="America/New_York",
    )

    projection = await resolver.resolve(
        "platform:user-1",
        datetime(2026, 3, 8, 8, 0, tzinfo=UTC),
        [],
        timezone="America/New_York",
        baselines=[schedule],
    )

    assert projection.state == "unknown"
    assert projection.basis == "none"
    assert projection.uncertainty is not None
    assert "does not exist" in projection.uncertainty


@pytest.mark.asyncio
async def test_correction_priority_and_exception_conflict_are_explicit():
    resolver = TemporalResolver()
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)
    correction = StateFact(
        id="correction",
        subject_id="platform:user-1",
        domain=DOMAIN,
        key="sleep",
        value="awake",
        source_observation_id=None,
        source_type="user_correction",
        confidence=None,
        valid_from=now - timedelta(minutes=5),
        valid_to=now + timedelta(hours=4),
        created_at=now - timedelta(minutes=5),
        status="active",
        created_by="user_correction",
    )
    explicit = StateFact(
        id="explicit",
        subject_id="platform:user-1",
        domain=DOMAIN,
        key="sleep",
        value="sleeping",
        source_observation_id="obs",
        source_type="user_expression",
        confidence=None,
        valid_from=now - timedelta(minutes=1),
        valid_to=now + timedelta(hours=8),
        created_at=now - timedelta(minutes=1),
        status="active",
        created_by="user",
    )
    corrected = await resolver.resolve(
        "platform:user-1",
        now,
        [correction, explicit],
        timezone="UTC",
    )
    assert corrected.state == "awake"
    assert corrected.basis == "correction"
    assert corrected.evidence_ids == ("correction",)

    exceptions = [
        StateException(
            id=f"exception-{index}",
            subject_id="platform:user-1",
            domain=DOMAIN,
            key="availability",
            value=value,
            valid_from=now - timedelta(hours=1),
            valid_to=now + timedelta(hours=1),
            status="active",
            source_observation_id=f"obs-{index}",
            created_at=now + timedelta(seconds=index),
        )
        for index, value in enumerate(("off", "working"), start=1)
    ]
    conflicted = await resolver.resolve(
        "platform:user-1",
        now,
        [],
        timezone="UTC",
        exceptions=exceptions,
    )
    assert conflicted.state == "unknown"
    assert conflicted.basis == "conflict"
    assert conflicted.evidence_ids == ("exception-1", "exception-2")
