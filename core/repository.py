"""Persistence protocol used by the Context State Engine core."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from .models import (
    BaselineChangeCandidate,
    Observation,
    ObservationSaveResult,
    ProcessingDecision,
    StateAudit,
    StateBaseline,
    StateException,
    StateFact,
)


class ObservationRepository(Protocol):
    """Persist Observations without exposing storage details to Core callers."""

    async def initialize(self) -> None:
        """Open and prepare the repository.

        Raises:
            ContextStateError: If the backing store cannot be initialized.
        """
        ...

    async def close(self) -> None:
        """Release repository resources."""
        ...

    async def save(self, observation: Observation) -> ObservationSaveResult:
        """Persist a validated Observation.

        Args:
            observation: Normalized observation to store.

        Returns:
            The stored observation and whether a new row was created.

        Raises:
            RepositoryNotInitializedError: If the repository is not open.
            PersistenceError: If persistence fails.
        """
        ...


class StateRepository(ObservationRepository, Protocol):
    """Extend Observation persistence with Fact and Audit operations."""

    async def list_pending_observations(self) -> list[Observation]:
        """Return pending Observations ordered for safe recovery.

        Returns:
            Pending Observations ordered by subject, domain, and observed time.
        """
        ...

    async def get_latest_processed_observed_at(
        self,
        subject_id: str,
        domain: str,
    ) -> datetime | None:
        """Return the newest processed Observation time for a subject/domain.

        Args:
            subject_id: Subject whose watermark is requested.
            domain: Domain whose watermark is requested.

        Returns:
            The newest processed ``observed_at`` value, or None.
        """
        ...

    async def list_active_facts(
        self,
        subject_id: str,
        domain: str,
    ) -> list[StateFact]:
        """Return active facts for one subject and domain.

        Time validity is evaluated by the Resolver, not by this query.

        Args:
            subject_id: Subject that owns the facts.
            domain: Domain to query.

        Returns:
            Facts whose business status is active.
        """
        ...

    async def apply_processing(
        self,
        observation_id: str,
        decision: ProcessingDecision | None,
    ) -> None:
        """Persist a domain decision atomically.

        Args:
            observation_id: Observation being processed.
            decision: Fact and Audit changes, or None to reject the observation.

        Raises:
            RepositoryNotInitializedError: If the repository is not open.
            PersistenceError: If the transaction fails.
        """
        ...

    async def list_active_exceptions(
        self,
        subject_id: str,
        domain: str,
    ) -> list[StateException]:
        """Return active exceptions for one subject and domain."""
        ...

    async def list_active_baselines(
        self,
        subject_id: str,
        domain: str,
    ) -> list[StateBaseline]:
        """Return active Baseline versions for one subject and domain."""
        ...

    async def get_subject_timezone(self, subject_id: str) -> str | None:
        """Return a saved subject timezone, if any."""
        ...

    async def set_subject_timezone(self, subject_id: str, timezone: str) -> None:
        """Persist a validated subject IANA timezone."""
        ...

    async def apply_correction(
        self,
        subject_id: str,
        domain: str,
        decision: ProcessingDecision,
    ) -> None:
        """Apply a correction decision atomically."""
        ...

    async def get_latest_pending_candidate(
        self,
        subject_id: str,
        domain: str,
    ) -> BaselineChangeCandidate | None:
        """Return the newest pending Baseline candidate."""
        ...

    async def confirm_baseline(
        self,
        subject_id: str,
        domain: str,
        confirmed_at: datetime,
    ) -> StateBaseline:
        """Confirm the newest pending candidate and activate a new version."""
        ...

    async def reject_baseline(
        self,
        subject_id: str,
        domain: str,
        rejected_at: datetime,
    ) -> BaselineChangeCandidate:
        """Reject the newest pending candidate without changing Baseline."""
        ...

    async def list_audits(
        self,
        subject_id: str,
        domain: str,
        limit: int = 20,
    ) -> list[StateAudit]:
        """Return newest Audit entries for one subject and domain."""
        ...
