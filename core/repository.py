"""Persistence protocol used by the Context State Engine core."""

from __future__ import annotations

from typing import Protocol

from .models import (
    Observation,
    ObservationSaveResult,
    ProcessingDecision,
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
