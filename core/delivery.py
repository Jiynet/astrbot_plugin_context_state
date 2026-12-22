"""Deterministic context delivery decisions independent of the host."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Protocol

from .models import ContextSnapshot

_RELEVANCE_KEYWORDS = (
    "状态",
    "作息",
    "时间安排",
    "日程",
    "睡",
    "醒",
    "上班",
    "下班",
    "工作",
    "休息",
    "方便",
    "打扰",
    "忙",
    "status",
    "schedule",
    "sleep",
    "awake",
    "working",
    "busy",
    "available",
)
_STATUS_QUESTIONS = (
    "我的状态",
    "当前状态",
    "我是什么状态",
    "我现在是什么状态",
    "我睡了吗",
    "我醒了吗",
    "我上班了吗",
    "我下班了吗",
    "我是在工作吗",
    "现在方便聊天吗",
    "what is my status",
    "am i sleeping",
    "am i awake",
    "am i working",
)


@dataclass(frozen=True, slots=True)
class DeliveryInput:
    """Inputs for one deterministic context delivery decision."""

    snapshot: ContextSnapshot
    current_message: str | None
    runtime_capabilities: frozenset[str]
    char_budget: int
    previous_fingerprints: frozenset[str] = field(default_factory=frozenset)
    turn_id: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryDecision:
    """Decision returned by a ContextDeliveryPolicy."""

    should_inject: bool
    reason: str
    payload: dict[str, object] | None = None
    fingerprint: str | None = None


class ContextDeliveryPolicy(Protocol):
    """Decide whether a snapshot should be delivered to the model."""

    def decide(self, data: DeliveryInput) -> DeliveryDecision:
        """Return a delivery decision and optional JSON payload."""
        ...


class DeterministicDeliveryPolicy:
    """Use simple relevance rules without calling an LLM."""

    def decide(self, data: DeliveryInput) -> DeliveryDecision:
        """Decide whether to inject the requested snapshot.

        Args:
            data: Snapshot, current message, capabilities, budget, and same-turn
                delivery fingerprints.

        Returns:
            A deterministic decision with a stable content fingerprint.
        """
        if "extra_user_content_parts" not in data.runtime_capabilities:
            return DeliveryDecision(
                should_inject=False,
                reason="runtime_unsupported",
            )
        if data.char_budget <= 0:
            return DeliveryDecision(
                should_inject=False,
                reason="budget_exhausted",
            )
        if data.snapshot.stale:
            return DeliveryDecision(
                should_inject=False,
                reason="snapshot_stale",
            )
        if not data.snapshot.projections:
            return DeliveryDecision(
                should_inject=False,
                reason="no_projections",
            )

        boundary = _message_boundary(data.current_message)
        explicit_question = any(pattern in boundary for pattern in _STATUS_QUESTIONS)
        relevant = explicit_question or any(
            keyword in boundary for keyword in _RELEVANCE_KEYWORDS
        )
        useful = any(
            projection.state != "unknown"
            or any(value != "unknown" for value in projection.attributes.values())
            for projection in data.snapshot.projections.values()
        )

        if not relevant:
            return DeliveryDecision(
                should_inject=False,
                reason="not_relevant",
            )
        if not useful and not explicit_question:
            return DeliveryDecision(
                should_inject=False,
                reason="no_useful_state",
            )

        fingerprint = _fingerprint(data.snapshot)
        if fingerprint in data.previous_fingerprints:
            return DeliveryDecision(
                should_inject=False,
                reason="duplicate_turn_delivery",
                fingerprint=fingerprint,
            )

        return DeliveryDecision(
            should_inject=True,
            reason="status_question" if explicit_question else "relevant_state",
            payload=data.snapshot.to_dict(),
            fingerprint=fingerprint,
        )


def _message_boundary(message: str | None) -> str:
    if not isinstance(message, str):
        return ""
    return message.strip().casefold()


def _fingerprint(snapshot: ContextSnapshot) -> str:
    normalized_projections = {
        domain: {
            "state": projection.state,
            "attributes": dict(projection.attributes),
            "basis": projection.basis,
            "valid_until": (
                projection.valid_until.isoformat()
                if projection.valid_until is not None
                else None
            ),
            "uncertainty": projection.uncertainty,
            "claims": [
                {
                    "key": claim.key,
                    "state": claim.state,
                    "attribute_value": claim.attribute_value,
                    "assertion_kind": claim.assertion_kind,
                    "basis": claim.basis,
                    "valid_until": (
                        claim.valid_until.isoformat()
                        if claim.valid_until is not None
                        else None
                    ),
                    "expiration_basis": claim.expiration_basis,
                    "uncertainty": claim.uncertainty,
                }
                for claim in projection.claims
            ],
        }
        for domain, projection in sorted(snapshot.projections.items())
    }
    content = {
        "timezone": snapshot.timezone,
        "projections": normalized_projections,
    }
    encoded = json.dumps(
        content,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
