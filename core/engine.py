"""Host-independent Observation ingestion Engine."""

from __future__ import annotations

import asyncio
import json
import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, cast

from .clock import Clock
from .errors import (
    ClockError,
    DomainNotRegisteredError,
    EngineNotInitializedError,
    ObservationValidationError,
)
from .models import (
    ContextSnapshot,
    ExtractionMethod,
    Observation,
    ObservationSaveResult,
    ProcessingStatus,
    SourceKind,
    StateProjection,
)
from .repository import ObservationRepository, StateRepository
from .resolver import DomainProcessor, DomainResolver

MAX_SUBJECT_ID_LENGTH = 512
MAX_OBSERVATION_ID_LENGTH = 128
MAX_DOMAIN_LENGTH = 64
MAX_OBSERVATION_TYPE_LENGTH = 128
MAX_SOURCE_ID_LENGTH = 512
MAX_IDEMPOTENCY_KEY_LENGTH = 512
MAX_RAW_REFERENCE_LENGTH = 2048
MAX_PAYLOAD_BYTES = 16 * 1024

_SOURCE_KINDS = frozenset(
    {
        "user_expression",
        "host_observation",
        "plugin",
        "system",
    }
)
_EXTRACTION_METHODS = frozenset({"rule", "llm", "structured_api"})
_PROCESSING_STATUSES = frozenset({"pending", "processed", "rejected", "failed"})
_STRUCTURED_NAME = re.compile(r"^[a-z][a-z0-9_.-]*$")


class ContextStateEngine:
    """Accept, validate, normalize, and persist Observations."""

    def __init__(
        self,
        repository: ObservationRepository,
        clock: Clock,
        *,
        processors: Mapping[str, DomainProcessor] | None = None,
        resolvers: Mapping[str, DomainResolver] | None = None,
    ) -> None:
        """Create an Engine over a repository and clock.

        Args:
            repository: Persistence implementation for Observations.
            clock: Clock used to stamp observations without an observed time.
            processors: Optional domain-specific Observation processors.
            resolvers: Optional domain-specific state resolvers.

        Raises:
            TypeError: If domain processing requires missing repository methods.
        """
        self._repository = repository
        self._clock = clock
        self._processors = dict(processors or {})
        self._resolvers = dict(resolvers or {})
        if self._processors or self._resolvers:
            required_methods = ("list_active_facts", "apply_processing")
            if any(
                not callable(getattr(repository, method, None))
                for method in required_methods
            ):
                raise TypeError(
                    "Repository must implement StateRepository for domain operations"
                )
        self._state_repository = cast(StateRepository, repository)
        self._subject_locks: dict[str, asyncio.Lock] = {}
        self._initialized = False

    async def initialize(self) -> None:
        """Initialize the repository and mark the Engine ready.

        Raises:
            ContextStateError: If repository initialization fails.
        """
        await self._repository.initialize()
        self._initialized = True

    async def close(self) -> None:
        """Stop accepting observations and close the repository."""
        self._initialized = False
        await self._repository.close()

    async def observe(
        self,
        subject_id: str,
        observation: Observation,
        *,
        timezone: str = "UTC",
    ) -> ObservationSaveResult:
        """Validate and persist one Observation.

        Observations for the same subject are serialized in call order.
        Different subjects use independent locks.

        Args:
            subject_id: Opaque subject identifier expected to match
                ``observation.subject_id``.
            observation: Observation supplied by an adapter or caller.
            timezone: User IANA timezone used by domain processing.

        Returns:
            The normalized stored observation and whether it was newly created.

        Raises:
            EngineNotInitializedError: If the Engine is not open.
            ClockError: If the Clock does not return a timezone-aware datetime.
            ObservationValidationError: If the Observation is invalid.
            PersistenceError: If the repository cannot persist the Observation.
        """
        self._require_initialized()
        received_at = self._read_clock()
        lock = self._subject_locks.setdefault(subject_id, asyncio.Lock())

        async with lock:
            self._require_initialized()
            normalized = self._normalize_observation(
                subject_id,
                observation,
                received_at,
            )
            saved = await self._repository.save(normalized)
            if not saved.created:
                return saved

            processor = self._processors.get(normalized.domain)
            if processor is None:
                return saved

            active_facts = await self._state_repository.list_active_facts(
                subject_id,
                normalized.domain,
            )
            decision = processor.process(
                normalized,
                active_facts,
                at=received_at,
                timezone=timezone,
            )
            await self._state_repository.apply_processing(
                normalized.id,
                decision,
            )
            final_status: ProcessingStatus = (
                "processed" if decision is not None else "rejected"
            )
            return ObservationSaveResult(
                observation=replace(
                    saved.observation,
                    processing_status=final_status,
                ),
                created=True,
            )

    async def resolve(
        self,
        subject_id: str,
        domain: str,
        at: datetime,
        *,
        timezone: str = "UTC",
    ) -> StateProjection:
        """Calculate one domain projection at a target time.

        Args:
            subject_id: Subject whose state is requested.
            domain: Registered domain name.
            at: Target timezone-aware time.
            timezone: User IANA timezone used by the domain.

        Returns:
            The domain state projection.

        Raises:
            EngineNotInitializedError: If the Engine is not open.
            DomainNotRegisteredError: If no resolver exists for the domain.
            ObservationValidationError: If subject, domain, or time is invalid.
        """
        self._require_initialized()
        self._validate_opaque_text(
            subject_id,
            field="subject_id",
            max_length=MAX_SUBJECT_ID_LENGTH,
        )
        normalized_domain = self._normalize_structured_name(
            domain,
            field="domain",
            max_length=MAX_DOMAIN_LENGTH,
        )
        resolver = self._resolvers.get(normalized_domain)
        if resolver is None:
            raise DomainNotRegisteredError(
                f"No resolver is registered for domain {normalized_domain!r}"
            )
        target_time = self._normalize_datetime(at, field="at")
        facts = await self._state_repository.list_active_facts(
            subject_id,
            normalized_domain,
        )
        return await resolver.resolve(
            subject_id,
            target_time,
            facts,
            timezone=timezone,
        )

    async def get_context(
        self,
        subject_id: str,
        domains: list[str] | None = None,
        at: datetime | None = None,
        *,
        timezone: str = "UTC",
    ) -> ContextSnapshot:
        """Return a read-only snapshot for the requested domains.

        Args:
            subject_id: Subject whose projections are requested.
            domains: Optional domain list; defaults to all registered domains.
            at: Optional target time; defaults to the Engine clock.
            timezone: User IANA timezone used by domain resolvers.

        Returns:
            A JSON-serializable, read-only ContextSnapshot.

        Raises:
            EngineNotInitializedError: If the Engine is not open.
            DomainNotRegisteredError: If a requested domain has no resolver.
            ObservationValidationError: If subject, domain, or time is invalid.
        """
        self._require_initialized()
        self._validate_opaque_text(
            subject_id,
            field="subject_id",
            max_length=MAX_SUBJECT_ID_LENGTH,
        )
        generated_at = self._read_clock()
        target_time = (
            generated_at if at is None else self._normalize_datetime(at, field="at")
        )

        if domains is None:
            selected_domains = sorted(self._resolvers)
        else:
            selected_domains = []
            for domain in domains:
                normalized_domain = self._normalize_structured_name(
                    domain,
                    field="domain",
                    max_length=MAX_DOMAIN_LENGTH,
                )
                if normalized_domain not in self._resolvers:
                    raise DomainNotRegisteredError(
                        f"No resolver is registered for domain {normalized_domain!r}"
                    )
                if normalized_domain not in selected_domains:
                    selected_domains.append(normalized_domain)

        projections: dict[str, StateProjection] = {}
        for domain in selected_domains:
            projections[domain] = await self.resolve(
                subject_id,
                domain,
                target_time,
                timezone=timezone,
            )

        return ContextSnapshot(
            subject_id=subject_id,
            generated_at=generated_at,
            timezone=timezone,
            projections=MappingProxyType(projections),
            snapshot_id=uuid.uuid4().hex,
        )

    def _require_initialized(self) -> None:
        if not self._initialized:
            raise EngineNotInitializedError(
                "ContextStateEngine is not initialized or has been closed"
            )

    def _read_clock(self) -> datetime:
        try:
            current = self._clock.now()
        except Exception as exc:
            raise ClockError("Clock failed to provide the current time") from exc
        if not isinstance(current, datetime):
            raise ClockError("Clock must return a datetime")
        if current.tzinfo is None or current.utcoffset() is None:
            raise ClockError("Clock must return a timezone-aware datetime")
        return current.astimezone(UTC)

    @classmethod
    def _normalize_observation(
        cls,
        subject_id: str,
        observation: Observation,
        received_at: datetime,
    ) -> Observation:
        if not isinstance(observation, Observation):
            raise ObservationValidationError(
                "observation must be an Observation instance"
            )

        cls._validate_opaque_text(
            subject_id,
            field="subject_id",
            max_length=MAX_SUBJECT_ID_LENGTH,
        )
        if observation.subject_id != subject_id:
            raise ObservationValidationError(
                "observation.subject_id must match subject_id"
            )

        cls._validate_opaque_text(
            observation.id,
            field="id",
            max_length=MAX_OBSERVATION_ID_LENGTH,
        )
        domain = cls._normalize_structured_name(
            observation.domain,
            field="domain",
            max_length=MAX_DOMAIN_LENGTH,
        )
        observation_type = cls._normalize_structured_name(
            observation.observation_type,
            field="observation_type",
            max_length=MAX_OBSERVATION_TYPE_LENGTH,
        )

        if not isinstance(observation.source_kind, str):
            raise ObservationValidationError("source_kind must be a string")
        source_kind = observation.source_kind.strip().lower()
        if source_kind not in _SOURCE_KINDS:
            raise ObservationValidationError(
                f"source_kind must be one of {sorted(_SOURCE_KINDS)}"
            )
        if observation.source_id is not None:
            cls._validate_opaque_text(
                observation.source_id,
                field="source_id",
                max_length=MAX_SOURCE_ID_LENGTH,
            )

        if not isinstance(observation.extraction_method, str):
            raise ObservationValidationError("extraction_method must be a string")
        extraction_method = observation.extraction_method.strip().lower()
        if extraction_method not in _EXTRACTION_METHODS:
            raise ObservationValidationError(
                f"extraction_method must be one of {sorted(_EXTRACTION_METHODS)}"
            )
        if observation.processing_status not in _PROCESSING_STATUSES:
            raise ObservationValidationError(
                "processing_status must be pending, processed, rejected, or failed"
            )
        if observation.processing_status != "pending":
            raise ObservationValidationError(
                "new observations must start with processing_status='pending'"
            )

        if observation.idempotency_key is not None:
            cls._validate_opaque_text(
                observation.idempotency_key,
                field="idempotency_key",
                max_length=MAX_IDEMPOTENCY_KEY_LENGTH,
            )
        if observation.raw_reference is not None:
            cls._validate_reference(observation.raw_reference)

        observed_at = (
            observation.observed_at
            if observation.observed_at is not None
            else received_at
        )
        normalized_observed_at = cls._normalize_datetime(
            observed_at,
            field="observed_at",
        )
        normalized_occurred_at = (
            cls._normalize_datetime(
                observation.occurred_at,
                field="occurred_at",
            )
            if observation.occurred_at is not None
            else None
        )
        cls._validate_confidence(
            observation.confidence,
            field="confidence",
        )
        cls._validate_confidence(
            observation.extraction_confidence,
            field="extraction_confidence",
        )
        normalized_payload = cls._normalize_payload(observation.payload)

        return replace(
            observation,
            domain=domain,
            observation_type=observation_type,
            payload=normalized_payload,
            source_kind=cast(SourceKind, source_kind),
            observed_at=normalized_observed_at,
            occurred_at=normalized_occurred_at,
            extraction_method=cast(ExtractionMethod, extraction_method),
            processing_status=cast(ProcessingStatus, "pending"),
        )

    @staticmethod
    def _validate_opaque_text(
        value: str,
        *,
        field: str,
        max_length: int,
    ) -> None:
        if not isinstance(value, str) or not value.strip():
            raise ObservationValidationError(f"{field} must be a non-empty string")
        if len(value) > max_length:
            raise ObservationValidationError(
                f"{field} must not exceed {max_length} characters"
            )
        if any(ord(character) < 32 for character in value):
            raise ObservationValidationError(
                f"{field} must not contain control characters"
            )

    @staticmethod
    def _normalize_structured_name(
        value: str,
        *,
        field: str,
        max_length: int,
    ) -> str:
        if not isinstance(value, str):
            raise ObservationValidationError(f"{field} must be a string")
        normalized = value.strip().lower()
        if not normalized:
            raise ObservationValidationError(f"{field} must not be empty")
        if len(normalized) > max_length:
            raise ObservationValidationError(
                f"{field} must not exceed {max_length} characters"
            )
        if not _STRUCTURED_NAME.fullmatch(normalized):
            raise ObservationValidationError(
                f"{field} must contain only lowercase letters, digits, '.', '_', or '-'"
            )
        return normalized

    @staticmethod
    def _validate_reference(value: str) -> None:
        if not isinstance(value, str):
            raise ObservationValidationError("raw_reference must be a string")
        if len(value) > MAX_RAW_REFERENCE_LENGTH:
            raise ObservationValidationError(
                f"raw_reference must not exceed {MAX_RAW_REFERENCE_LENGTH} characters"
            )
        if "\x00" in value:
            raise ObservationValidationError("raw_reference must not contain NUL")

    @staticmethod
    def _normalize_datetime(value: datetime, *, field: str) -> datetime:
        if not isinstance(value, datetime):
            raise ObservationValidationError(f"{field} must be a datetime")
        if value.tzinfo is None or value.utcoffset() is None:
            raise ObservationValidationError(
                f"{field} must be a timezone-aware datetime"
            )
        return value.astimezone(UTC)

    @staticmethod
    def _validate_confidence(value: float | None, *, field: str) -> None:
        if value is None:
            return
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0.0 <= value <= 1.0
        ):
            raise ObservationValidationError(
                f"{field} must be a finite number between 0 and 1"
            )

    @staticmethod
    def _normalize_payload(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ObservationValidationError("payload must be a JSON object")
        try:
            serialized = json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as exc:
            raise ObservationValidationError(
                "payload must contain only JSON-compatible values"
            ) from exc
        if len(serialized.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ObservationValidationError(
                f"payload must not exceed {MAX_PAYLOAD_BYTES} UTF-8 bytes"
            )
        return cast(dict[str, Any], json.loads(serialized))
