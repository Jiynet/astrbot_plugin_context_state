"""Persistence protocol used by the Context State Engine core."""

from __future__ import annotations

from typing import Protocol

from .models import Observation, ObservationSaveResult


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
