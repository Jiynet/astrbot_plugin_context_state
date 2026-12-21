"""Read-only Temporal state resolution."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from ...core.models import StateFact, StateProjection, immutable_mapping
from .errors import TemporalRuleError
from .models import DOMAIN, require_timezone


class TemporalResolver:
    """Resolve the current Temporal state from active explicit facts."""

    domain = DOMAIN

    async def resolve(
        self,
        subject_id: str,
        at: datetime,
        facts: list[StateFact],
        *,
        timezone: str,
    ) -> StateProjection:
        """Calculate a deterministic Temporal Projection.

        Args:
            subject_id: Subject whose state is requested.
            at: Target aware time for calculation.
            facts: Candidate facts loaded for the subject and domain.
            timezone: User IANA timezone.

        Returns:
            A Projection explaining the current state or uncertainty.

        Raises:
            TemporalRuleError: If the target time or timezone is invalid.
        """
        if at.tzinfo is None or at.utcoffset() is None:
            raise TemporalRuleError("Temporal resolution time must be timezone-aware")
        target_time = at.astimezone(UTC)
        require_timezone(timezone)

        valid = [
            fact
            for fact in facts
            if fact.subject_id == subject_id
            and fact.domain == DOMAIN
            and fact.status == "active"
            and fact.valid_from <= target_time
            and (fact.valid_to is None or target_time < fact.valid_to)
        ]
        if not valid:
            return StateProjection(
                subject_id=subject_id,
                domain=DOMAIN,
                state="unknown",
                attributes=immutable_mapping({}),
                as_of=target_time,
                uncertainty="No currently valid explicit Temporal fact",
                basis="none",
                reason="No active explicit fact is valid at the requested time",
                evidence_ids=(),
            )

        by_key: dict[str, list[StateFact]] = {}
        for fact in valid:
            by_key.setdefault(fact.key, []).append(fact)

        selected: dict[str, StateFact] = {}
        attributes: dict[str, Any] = {}
        conflict_ids: list[str] = []
        for key, key_facts in sorted(by_key.items()):
            value_tokens = {self._value_token(fact.value) for fact in key_facts}
            if len(value_tokens) > 1:
                attributes[key] = "unknown"
                conflict_ids.extend(fact.id for fact in key_facts)
                continue
            chosen = max(
                key_facts,
                key=lambda fact: (fact.valid_from, fact.created_at, fact.id),
            )
            selected[key] = chosen
            attributes[key] = chosen.value

        if conflict_ids:
            return StateProjection(
                subject_id=subject_id,
                domain=DOMAIN,
                state="unknown",
                attributes=immutable_mapping(attributes),
                as_of=target_time,
                uncertainty="Conflicting explicit Temporal facts are valid together",
                basis="conflict",
                reason="Multiple active explicit facts disagree within the same dimension",
                evidence_ids=tuple(sorted(conflict_ids)),
            )

        primary = max(
            selected.values(),
            key=lambda fact: (fact.valid_from, fact.created_at, fact.id),
        )
        if not isinstance(primary.value, str):
            return StateProjection(
                subject_id=subject_id,
                domain=DOMAIN,
                state="unknown",
                attributes=immutable_mapping(attributes),
                as_of=target_time,
                uncertainty="Selected explicit fact has an unsupported value",
                basis="explicit_fact",
                reason=f"Fact {primary.id} does not contain a Temporal state string",
                evidence_ids=(primary.id,),
            )

        return StateProjection(
            subject_id=subject_id,
            domain=DOMAIN,
            state=primary.value,
            attributes=immutable_mapping(attributes),
            confidence=primary.confidence,
            evidence_ids=(primary.id,),
            as_of=target_time,
            valid_until=primary.valid_to,
            basis="explicit_fact",
            reason=f"Latest valid explicit fact {primary.id} selects {primary.value}",
        )

    @staticmethod
    def _value_token(value: Any) -> str:
        try:
            return json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except TypeError:
            return repr(value)
