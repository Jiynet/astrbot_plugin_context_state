"""Error types exposed by the Context State Engine core."""


class ContextStateError(Exception):
    """Base error for Context State Engine operations."""


class ObservationValidationError(ContextStateError, ValueError):
    """Raised when an Observation violates the input contract."""


class ClockError(ContextStateError, RuntimeError):
    """Raised when the configured Clock cannot provide a valid UTC time."""


class EngineNotInitializedError(ContextStateError, RuntimeError):
    """Raised when an Engine is used before initialization or after closing."""


class DomainNotRegisteredError(ContextStateError, LookupError):
    """Raised when no processor or resolver is registered for a domain."""


class BaselineCandidateNotFoundError(ContextStateError, LookupError):
    """Raised when a subject has no pending Baseline candidate."""


class CorrectionError(ContextStateError, ValueError):
    """Raised when a requested state correction cannot be planned safely."""


class RepositoryNotInitializedError(ContextStateError, RuntimeError):
    """Raised when a repository is used before initialization or after closing."""


class DatabaseError(ContextStateError, RuntimeError):
    """Base error for SQLite persistence failures."""


class DatabaseInitializationError(DatabaseError):
    """Raised when the SQLite database cannot be opened or configured."""


class MigrationError(DatabaseError):
    """Raised when a schema migration cannot be applied atomically."""


class SchemaVersionError(MigrationError):
    """Raised when the database schema is newer than the supported code."""


class PersistenceError(DatabaseError):
    """Raised when an Observation cannot be persisted."""
