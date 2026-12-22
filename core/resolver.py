"""Domain processing and state resolution protocols."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from .models import (
    Observation,
    ProcessingDecision,
    StateBaseline,
    StateCorrection,
    StateException,
    StateFact,
    StateProjection,
)


class DomainProcessor(Protocol):
    """Convert one persisted Observation into a domain state decision."""

    domain: str

    def process(
        self,
        observation: Observation,
        active_facts: list[StateFact],
        *,
        active_exceptions: list[StateException] | None = None,
        at: datetime,
        timezone: str,
    ) -> ProcessingDecision | None:
        """Return a fact transition or None when the Observation is ignored."""
        ...


class DomainResolver(Protocol):
    """Calculate a read-only Projection from already-loaded facts."""

    domain: str

    async def resolve(
        self,
        subject_id: str,
        at: datetime,
        facts: list[StateFact],
        *,
        timezone: str,
        exceptions: list[StateException] | None = None,
        baselines: list[StateBaseline] | None = None,
    ) -> StateProjection:
        """Calculate the current state at one time and timezone."""
        ...


class DomainCorrector(Protocol):
    """Translate an authorized correction into auditable state changes."""

    domain: str

    def plan_correction(
        self,
        correction: StateCorrection,
        active_facts: list[StateFact],
        active_exceptions: list[StateException],
        *,
        at: datetime,
        timezone: str,
    ) -> ProcessingDecision:
        """Return an auditable correction decision."""
        ...
