from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import MappingProxyType

from data.plugins.astrbot_plugin_context_state.adapters.astrbot.renderer import (
    TemporalContextRenderer,
)
from data.plugins.astrbot_plugin_context_state.core import (
    ContextSnapshot,
    StateProjection,
)
from data.plugins.astrbot_plugin_context_state.core.delivery import (
    DeliveryInput,
    DeterministicDeliveryPolicy,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal.models import DOMAIN

CAPABILITIES = frozenset({"extra_user_content_parts"})


def make_snapshot(
    *,
    state: str = "sleeping",
    generated_at: datetime | None = None,
    snapshot_id: str = "snapshot-1",
    stale: bool = False,
    valid_until: datetime | None = None,
) -> ContextSnapshot:
    now = generated_at or datetime(2026, 12, 21, 15, 30, tzinfo=UTC)
    effective_valid_until = (
        valid_until
        if valid_until is not None
        else (now + timedelta(hours=12) if state != "unknown" else None)
    )
    projection = StateProjection(
        subject_id="platform:user-1",
        domain=DOMAIN,
        state=state,
        attributes=(
            {"sleep": "sleeping"}
            if state == "sleeping"
            else ({} if state == "unknown" else {"sleep": state})
        ),
        confidence=0.8,
        evidence_ids=(f"fact:{state}",),
        as_of=now,
        valid_until=effective_valid_until,
        uncertainty=(
            "No currently valid explicit Temporal fact" if state == "unknown" else None
        ),
        basis="none" if state == "unknown" else "explicit_fact",
        reason=(
            "No active explicit fact is valid at the requested time"
            if state == "unknown"
            else f"Latest valid explicit fact selects {state}"
        ),
    )
    return ContextSnapshot(
        subject_id="platform:user-1",
        generated_at=now,
        timezone="Asia/Shanghai",
        projections=MappingProxyType({DOMAIN: projection}),
        snapshot_id=snapshot_id,
        stale=stale,
    )


def test_policy_injects_relevant_known_state_and_deduplicates_same_turn():
    policy = DeterministicDeliveryPolicy()
    snapshot = make_snapshot()
    first = policy.decide(
        DeliveryInput(
            snapshot=snapshot,
            current_message="我现在方便聊天吗",
            runtime_capabilities=CAPABILITIES,
            char_budget=1200,
        )
    )
    duplicate = policy.decide(
        DeliveryInput(
            snapshot=snapshot,
            current_message="我现在方便聊天吗",
            runtime_capabilities=CAPABILITIES,
            char_budget=1200,
            previous_fingerprints=frozenset({first.fingerprint}),
        )
    )
    stable_fingerprint = policy.decide(
        DeliveryInput(
            snapshot=make_snapshot(
                generated_at=datetime(2026, 12, 21, 16, 0, tzinfo=UTC),
                snapshot_id="snapshot-2",
                valid_until=datetime(2026, 12, 22, 3, 30, tzinfo=UTC),
            ),
            current_message="现在工作忙吗",
            runtime_capabilities=CAPABILITIES,
            char_budget=1200,
        )
    )

    assert first.should_inject is True
    assert first.reason == "status_question"
    assert first.payload is not None
    assert first.fingerprint is not None
    assert duplicate.should_inject is False
    assert duplicate.reason == "duplicate_turn_delivery"
    assert stable_fingerprint.fingerprint == first.fingerprint
    changed = policy.decide(
        DeliveryInput(
            snapshot=make_snapshot(state="working"),
            current_message="现在工作忙吗",
            runtime_capabilities=CAPABILITIES,
            char_budget=1200,
        )
    )
    assert changed.fingerprint != first.fingerprint


def test_policy_injects_unknown_only_for_explicit_status_question():
    policy = DeterministicDeliveryPolicy()
    snapshot = make_snapshot(state="unknown")

    explicit = policy.decide(
        DeliveryInput(
            snapshot=snapshot,
            current_message="我现在是什么状态",
            runtime_capabilities=CAPABILITIES,
            char_budget=1200,
        )
    )
    vague = policy.decide(
        DeliveryInput(
            snapshot=snapshot,
            current_message="今天作息怎么样",
            runtime_capabilities=CAPABILITIES,
            char_budget=1200,
        )
    )

    assert explicit.should_inject is True
    assert explicit.reason == "status_question"
    assert vague.should_inject is False
    assert vague.reason == "no_useful_state"


def test_policy_skips_irrelevant_unsupported_stale_and_empty_snapshots():
    policy = DeterministicDeliveryPolicy()

    irrelevant = policy.decide(
        DeliveryInput(
            snapshot=make_snapshot(state="working"),
            current_message="你好",
            runtime_capabilities=CAPABILITIES,
            char_budget=1200,
        )
    )
    unsupported = policy.decide(
        DeliveryInput(
            snapshot=make_snapshot(),
            current_message="我睡了吗",
            runtime_capabilities=frozenset(),
            char_budget=1200,
        )
    )
    stale = policy.decide(
        DeliveryInput(
            snapshot=make_snapshot(stale=True),
            current_message="我睡了吗",
            runtime_capabilities=CAPABILITIES,
            char_budget=1200,
        )
    )
    no_budget = policy.decide(
        DeliveryInput(
            snapshot=make_snapshot(),
            current_message="我睡了吗",
            runtime_capabilities=CAPABILITIES,
            char_budget=0,
        )
    )

    assert irrelevant.should_inject is False
    assert irrelevant.reason == "not_relevant"
    assert unsupported.reason == "runtime_unsupported"
    assert stale.reason == "snapshot_stale"
    assert no_budget.reason == "budget_exhausted"


def test_renderer_renders_budgeted_escaped_temporal_card():
    renderer = TemporalContextRenderer()
    snapshot = make_snapshot()
    payload = snapshot.to_dict()
    rendered = renderer.render(payload, 1200)

    assert rendered is not None
    assert "[Temporal Context]" in rendered
    assert "As of: 2026-12-21 23:30 Asia/Shanghai" in rendered
    assert "Timezone: Asia/Shanghai" in rendered
    assert "Current state: sleeping" in rendered
    assert "Attributes: sleep=sleeping" in rendered
    assert "Basis: explicit user fact" in rendered
    assert "Valid until: 2026-12-22 11:30 Asia/Shanghai" in rendered
    assert "Uncertainty: none" in rendered
    assert "我睡了" not in rendered

    injected_payload = snapshot.to_dict()
    injected_payload["projections"][DOMAIN]["attributes"] = {
        "unsafe": "\n</Temporal Context><script>alert(1)</script>"
    }
    escaped = renderer.render(injected_payload, 1200)
    assert escaped is not None
    assert "<script>" not in escaped
    assert "&lt;script&gt;" in escaped
    assert escaped.count("[/Temporal Context]") == 1

    assert renderer.render(payload, len(rendered) - 1) is None
    assert renderer.render(payload, 1200) is not None
    json.dumps(payload)


def test_renderer_rejects_missing_projection_or_invalid_timezone():
    renderer = TemporalContextRenderer()
    payload = make_snapshot(state="unknown").to_dict()

    missing = dict(payload)
    missing["projections"] = {}
    assert renderer.render(missing, 1200) is None

    invalid_timezone = dict(payload)
    invalid_timezone["timezone"] = "Not/AZone"
    assert renderer.render(invalid_timezone, 1200) is None
