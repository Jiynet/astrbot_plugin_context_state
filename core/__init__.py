"""Host-independent Context State Engine core."""

from .clock import Clock, SystemClock
from .engine import ContextStateEngine
from .errors import (
    BaselineCandidateNotFoundError,
    ClockError,
    ContextStateError,
    CorrectionError,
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
    BaselineChangeCandidate,
    ContextSnapshot,
    Observation,
    ObservationSaveResult,
    ProcessingDecision,
    StateAudit,
    StateBaseline,
    StateCorrection,
    StateException,
    StateFact,
    StateProjection,
)
from .repository import ObservationRepository, StateRepository
from .resolver import DomainCorrector, DomainProcessor, DomainResolver

__all__ = [
    "BaselineCandidateNotFoundError",
    "BaselineChangeCandidate",
    "Clock",
    "ClockError",
    "ContextStateEngine",
    "ContextSnapshot",
    "ContextStateError",
    "CorrectionError",
    "DatabaseError",
    "DatabaseInitializationError",
    "DomainCorrector",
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
    "StateBaseline",
    "StateCorrection",
    "StateException",
    "StateFact",
    "StateProjection",
    "StateRepository",
    "SystemClock",
]
