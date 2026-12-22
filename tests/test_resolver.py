from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from data.plugins.astrbot_plugin_context_state.core import StateFact
from data.plugins.astrbot_plugin_context_state.domains.temporal import (
    TemporalResolver,
    TemporalRuleError,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal.models import DOMAIN


def make_fact(
    *,
    fact_id: str,
    key: str,
    value: object,
    valid_from: datetime,
    valid_to: datetime | None = None,
    created_at: datetime | None = None,
) -> StateFact:
    return StateFact(
        id=fact_id,
        subject_id="platform:user-1",
        domain=DOMAIN,
        key=key,
        value=value,
        source_observation_id=f"obs:{fact_id}",
        source_type="user_expression",
        confidence=0.8,
        valid_from=valid_from,
        valid_to=valid_to,
        created_at=created_at or valid_from,
        status="active",
        created_by="user",
        expiration_basis="default_ttl" if valid_to is not None else None,
    )


@pytest.mark.asyncio
async def test_resolver_returns_unknown_without_valid_facts():
    resolver = TemporalResolver()
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)
    expired = make_fact(
        fact_id="expired",
        key="sleep",
        value="sleeping",
        valid_from=now - timedelta(hours=12),
        valid_to=now,
    )

    projection = await resolver.resolve(
        "platform:user-1",
        now,
        [expired],
        timezone="UTC",
    )

    assert projection.state == "unknown"
    assert projection.attributes == {}
    assert projection.evidence_ids == ()
    assert (
        projection.uncertainty
        == "No currently valid explicit or confirmed Temporal state"
    )


@pytest.mark.asyncio
async def test_resolver_returns_unknown_for_conflicting_values():
    resolver = TemporalResolver()
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)
    sleeping = make_fact(
        fact_id="sleeping",
        key="sleep",
        value="sleeping",
        valid_from=now - timedelta(minutes=10),
        valid_to=now + timedelta(hours=8),
    )
    awake = make_fact(
        fact_id="awake",
        key="sleep",
        value="awake",
        valid_from=now - timedelta(minutes=5),
        valid_to=now + timedelta(hours=4),
    )

    projection = await resolver.resolve(
        "platform:user-1",
        now,
        [sleeping, awake],
        timezone="UTC",
    )

    assert projection.state == "unknown"
    assert projection.attributes == {"sleep": "unknown"}
    assert projection.basis == "conflict"
    assert projection.evidence_ids == ("awake", "sleeping")
    assert projection.uncertainty is not None
    assert "disagree" in projection.reason


@pytest.mark.asyncio
async def test_resolver_preserves_multiple_dimensions_and_chooses_latest_state():
    resolver = TemporalResolver()
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)
    awake = make_fact(
        fact_id="awake",
        key="sleep",
        value="awake",
        valid_from=now - timedelta(hours=2),
        valid_to=now + timedelta(hours=2),
    )
    working = make_fact(
        fact_id="working",
        key="work",
        value="working",
        valid_from=now - timedelta(hours=1),
        valid_to=now + timedelta(hours=3),
    )

    projection = await resolver.resolve(
        "platform:user-1",
        now,
        [awake, working],
        timezone="UTC",
    )

    assert projection.state == "working"
    assert projection.attributes == {"sleep": "awake", "work": "working"}
    assert projection.evidence_ids == ("working",)
    assert projection.valid_until == working.valid_to
    assert {claim.key: claim.assertion_kind for claim in projection.claims} == {
        "sleep": "observed",
        "work": "observed",
    }
    assert all(
        claim.expiration_basis == "default_ttl"
        for claim in projection.claims
    )


@pytest.mark.asyncio
async def test_resolver_rejects_invalid_timezone_and_unsupported_value():
    resolver = TemporalResolver()
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)

    with pytest.raises(TemporalRuleError):
        await resolver.resolve(
            "platform:user-1",
            now,
            [],
            timezone="Not/AZone",
        )

    unsupported = make_fact(
        fact_id="unsupported",
        key="sleep",
        value={"nested": "value"},
        valid_from=now - timedelta(minutes=1),
        valid_to=now + timedelta(hours=1),
    )
    projection = await resolver.resolve(
        "platform:user-1",
        now,
        [unsupported],
        timezone="UTC",
    )
    assert projection.state == "unknown"
    assert (
        projection.uncertainty
        == "Selected Temporal source has an unsupported value"
    )
