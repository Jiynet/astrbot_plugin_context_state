"""Host-independent Context State Engine core."""

from .clock import Clock, SystemClock
from .engine import ContextStateEngine
from .errors import (
    ClockError,
    ContextStateError,
    DatabaseError,
    DatabaseInitializationError,
    DomainNotRegisteredError,
    EngineNotInitializedError,
    MigrationError,
    ObservationValidationError,
    PersistenceError,
    RepositoryNotInitializedError,
    SchemaVersionError,
)
from .models import (
    ContextSnapshot,
    Observation,
    ObservationSaveResult,
    ProcessingDecision,
    StateAudit,
    StateFact,
    StateProjection,
)
from .repository import ObservationRepository, StateRepository
from .resolver import DomainProcessor, DomainResolver

__all__ = [
    "Clock",
    "ClockError",
    "ContextStateEngine",
    "ContextSnapshot",
    "ContextStateError",
    "DatabaseError",
    "DatabaseInitializationError",
    "DomainNotRegisteredError",
    "DomainProcessor",
    "DomainResolver",
    "EngineNotInitializedError",
    "MigrationError",
    "Observation",
    "ObservationRepository",
    "ObservationSaveResult",
    "ObservationValidationError",
    "PersistenceError",
    "ProcessingDecision",
    "RepositoryNotInitializedError",
    "SchemaVersionError",
    "StateAudit",
    "StateFact",
    "StateProjection",
    "StateRepository",
    "SystemClock",
]
