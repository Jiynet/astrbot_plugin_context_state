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
from time import perf_counter
from types import MappingProxyType
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .clock import Clock
from .errors import (
    ClockError,
    CorrectionError,
    DomainNotRegisteredError,
    EngineNotInitializedError,
    ObservationValidationError,
)
from .models import (
    BaselineChangeCandidate,
    ContextSnapshot,
    ExtractionMethod,
    Observation,
    ObservationSaveResult,
    ProcessingDecision,
    ProcessingStatus,
    SourceKind,
    StateAudit,
    StateBaseline,
    StateCorrection,
    StateProjection,
)
from .observability import NullTelemetry, TelemetrySink
from .repository import ObservationRepository, StateRepository
from .resolver import DomainCorrector, DomainProcessor, DomainResolver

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
        correctors: Mapping[str, DomainCorrector] | None = None,
        telemetry: TelemetrySink | None = None,
    ) -> None:
        """Create an Engine over a repository and clock.

        Args:
            repository: Persistence implementation for Observations.
            clock: Clock used to stamp observations without an observed time.
            processors: Optional domain-specific Observation processors.
            resolvers: Optional domain-specific state resolvers.
            correctors: Optional domain-specific correction planners.
            telemetry: Optional privacy-safe structured telemetry sink.

        Raises:
            TypeError: If domain processing requires missing repository methods.
        """
        self._repository = repository
        self._clock = clock
        self._processors = dict(processors or {})
        self._resolvers = dict(resolvers or {})
        self._correctors = dict(correctors or {})
        self._telemetry = telemetry or NullTelemetry()
        if self._processors or self._resolvers or self._correctors:
            required_methods = (
                "list_active_facts",
                "list_active_exceptions",
                "list_active_baselines",
                "list_pending_observations",
                "get_latest_processed_observed_at",
                "apply_processing",
                "apply_correction",
                "get_subject_timezone",
                "set_subject_timezone",
                "get_latest_pending_candidate",
                "confirm_baseline",
                "reject_baseline",
                "list_audits",
            )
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
        self._recovery_attempted = False

    async def initialize(self) -> None:
        """Initialize the repository and mark the Engine ready.

        Raises:
            ContextStateError: If repository initialization fails.
        """
        await self._repository.initialize()
        self._initialized = True
        if self._processors and not self._recovery_attempted:
            self._recovery_attempted = True
            await self._recover_pending_observations()

    async def close(self) -> None:
        """Stop accepting observations and close the repository."""
        self._initialized = False
        await self._repository.close()
        self._recovery_attempted = False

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
        try:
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
                    self._telemetry.record(
                        "observation.duplicate",
                        subject_id=subject_id,
                        domain=normalized.domain,
                        reason_code="idempotency_key",
                        schema_version=1,
                    )
                    return saved

                final_status = await self._process_persisted_observation(
                    normalized,
                    processing_at=received_at,
                    timezone=timezone,
                )
                if final_status is None:
                    self._telemetry.record(
                        "observation.accepted",
                        subject_id=subject_id,
                        domain=normalized.domain,
                        reason_code="pending",
                        schema_version=1,
                    )
                    return saved

                return ObservationSaveResult(
                    observation=replace(
                        saved.observation,
                        processing_status=final_status,
                    ),
                    created=True,
                )
        except ObservationValidationError:
            self._telemetry.record(
                "observation.rejected",
                subject_id=subject_id,
                reason_code="validation_error",
                schema_version=1,
            )
            raise
        except Exception as exc:
            self._telemetry.record(
                "observation.failed",
                subject_id=subject_id,
                reason_code=type(exc).__name__,
                schema_version=1,
            )
            raise

    async def _process_persisted_observation(
        self,
        observation: Observation,
        *,
        processing_at: datetime,
        timezone: str,
    ) -> ProcessingStatus | None:
        processor = self._processors.get(observation.domain)
        if processor is None:
            return None

        active_facts = await self._state_repository.list_active_facts(
            observation.subject_id,
            observation.domain,
        )
        active_exceptions = await self._state_repository.list_active_exceptions(
            observation.subject_id,
            observation.domain,
        )
        effective_timezone = await self._effective_timezone(
            observation.subject_id,
            timezone,
        )
        decision = processor.process(
            observation,
            active_facts,
            active_exceptions=active_exceptions,
            at=processing_at,
            timezone=effective_timezone,
        )
        await self._state_repository.apply_processing(
            observation.id,
            decision,
        )
        final_status: ProcessingStatus = (
            "processed" if decision is not None else "rejected"
        )
        if decision is None:
            self._telemetry.record(
                "observation.rejected",
                subject_id=observation.subject_id,
                domain=observation.domain,
                reason_code="ignored_by_processor",
                schema_version=1,
            )
        else:
            self._telemetry.record(
                "observation.accepted",
                subject_id=observation.subject_id,
                domain=observation.domain,
                reason_code="processed",
                schema_version=1,
            )
            self._record_decision(
                observation.subject_id,
                observation.domain,
                decision,
            )
        return final_status

    async def _recover_pending_observations(self) -> None:
        try:
            pending = await self._state_repository.list_pending_observations()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._telemetry.record(
                "observation.recovery_failed",
                reason_code=type(exc).__name__,
                schema_version=1,
            )
            return
        if not pending:
            return

        grouped: dict[str, dict[str, list[Observation]]] = {}
        for observation in pending:
            grouped.setdefault(observation.subject_id, {}).setdefault(
                observation.domain,
                [],
            ).append(observation)

        for subject_id in sorted(grouped):
            lock = self._subject_locks.setdefault(subject_id, asyncio.Lock())
            async with lock:
                for domain in sorted(grouped[subject_id]):
                    await self._recover_pending_domain(
                        subject_id,
                        domain,
                        grouped[subject_id][domain],
                    )

    async def _recover_pending_domain(
        self,
        subject_id: str,
        domain: str,
        pending: list[Observation],
    ) -> None:
        if domain not in self._processors:
            self._telemetry.record(
                "observation.recovery_skipped",
                subject_id=subject_id,
                domain=domain,
                reason_code="processor_unavailable",
                schema_version=1,
            )
            return
        try:
            watermark = await self._state_repository.get_latest_processed_observed_at(
                subject_id,
                domain,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._telemetry.record(
                "observation.recovery_failed",
                subject_id=subject_id,
                domain=domain,
                reason_code=type(exc).__name__,
                schema_version=1,
            )
            return

        for observation in pending:
            observed_at = observation.observed_at
            if observed_at is None:
                self._telemetry.record(
                    "observation.recovery_failed",
                    subject_id=subject_id,
                    domain=domain,
                    reason_code="missing_observed_at",
                    schema_version=1,
                )
                break
            if watermark is not None and observed_at <= watermark:
                try:
                    await self._state_repository.apply_processing(
                        observation.id,
                        None,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._telemetry.record(
                        "observation.recovery_failed",
                        subject_id=subject_id,
                        domain=domain,
                        reason_code=type(exc).__name__,
                        schema_version=1,
                    )
                    break
                self._telemetry.record(
                    "observation.recovery_rejected",
                    subject_id=subject_id,
                    domain=domain,
                    reason_code="stale_watermark",
                    schema_version=1,
                )
                continue

            try:
                processing_at = self._read_clock()
                final_status = await self._process_persisted_observation(
                    observation,
                    processing_at=processing_at,
                    timezone="UTC",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._telemetry.record(
                    "observation.recovery_failed",
                    subject_id=subject_id,
                    domain=domain,
                    reason_code=type(exc).__name__,
                    schema_version=1,
                )
                break
            if final_status is None:
                self._telemetry.record(
                    "observation.recovery_skipped",
                    subject_id=subject_id,
                    domain=domain,
                    reason_code="processor_unavailable",
                    schema_version=1,
                )
                break
            self._telemetry.record(
                "observation.recovered",
                subject_id=subject_id,
                domain=domain,
                reason_code=final_status,
                schema_version=1,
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
        started = perf_counter()
        try:
            effective_timezone = await self._effective_timezone(
                subject_id,
                timezone,
            )
            facts = await self._state_repository.list_active_facts(
                subject_id,
                normalized_domain,
            )
            exceptions = await self._state_repository.list_active_exceptions(
                subject_id,
                normalized_domain,
            )
            baselines = await self._state_repository.list_active_baselines(
                subject_id,
                normalized_domain,
            )
            projection = await resolver.resolve(
                subject_id,
                target_time,
                facts,
                timezone=effective_timezone,
                exceptions=exceptions,
                baselines=baselines,
            )
        except Exception as exc:
            self._telemetry.record(
                "projection.failed",
                subject_id=subject_id,
                domain=normalized_domain,
                reason_code=type(exc).__name__,
                duration_ms=(perf_counter() - started) * 1000,
                schema_version=1,
            )
            raise
        self._telemetry.record(
            "projection.resolved"
            if projection.state != "unknown"
            else "projection.unknown",
            subject_id=subject_id,
            domain=normalized_domain,
            duration_ms=(perf_counter() - started) * 1000,
            schema_version=1,
        )
        return projection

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
        effective_timezone = await self._effective_timezone(
            subject_id,
            timezone,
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
                timezone=effective_timezone,
            )

        return ContextSnapshot(
            subject_id=subject_id,
            generated_at=generated_at,
            timezone=effective_timezone,
            projections=MappingProxyType(projections),
            snapshot_id=uuid.uuid4().hex,
        )

    async def correct(
        self,
        subject_id: str,
        correction: StateCorrection,
        *,
        timezone: str = "UTC",
    ) -> None:
        """Apply an authorized, domain-planned correction atomically."""
        self._require_initialized()
        self._validate_opaque_text(
            subject_id,
            field="subject_id",
            max_length=MAX_SUBJECT_ID_LENGTH,
        )
        if not isinstance(correction, StateCorrection):
            raise CorrectionError("correction must be a StateCorrection instance")
        if correction.subject_id != subject_id:
            raise CorrectionError("Correction subject does not match caller subject")
        normalized_domain = self._normalize_structured_name(
            correction.domain,
            field="domain",
            max_length=MAX_DOMAIN_LENGTH,
        )
        corrector = self._correctors.get(normalized_domain)
        if corrector is None:
            raise DomainNotRegisteredError(
                f"No corrector is registered for domain {normalized_domain!r}"
            )
        effective_timezone = await self._effective_timezone(
            subject_id,
            timezone,
        )
        facts = await self._state_repository.list_active_facts(
            subject_id,
            normalized_domain,
        )
        exceptions = await self._state_repository.list_active_exceptions(
            subject_id,
            normalized_domain,
        )
        decision = corrector.plan_correction(
            replace(correction, domain=normalized_domain),
            facts,
            exceptions,
            at=self._read_clock(),
            timezone=effective_timezone,
        )
        await self._state_repository.apply_correction(
            subject_id,
            normalized_domain,
            decision,
        )
        self._telemetry.record(
            "correction.applied",
            subject_id=subject_id,
            domain=normalized_domain,
            schema_version=1,
        )
        self._record_decision(subject_id, normalized_domain, decision)

    async def get_history(
        self,
        subject_id: str,
        domain: str,
        limit: int = 20,
    ) -> list[StateAudit]:
        """Return recent Audit entries for one subject and domain."""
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
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ObservationValidationError("history limit must be a positive integer")
        return await self._state_repository.list_audits(
            subject_id,
            normalized_domain,
            min(limit, 100),
        )

    async def get_subject_timezone(self, subject_id: str) -> str | None:
        """Return the subject's saved IANA timezone, if configured."""
        self._require_initialized()
        self._validate_opaque_text(
            subject_id,
            field="subject_id",
            max_length=MAX_SUBJECT_ID_LENGTH,
        )
        return await self._state_repository.get_subject_timezone(subject_id)

    async def set_subject_timezone(
        self,
        subject_id: str,
        timezone: str,
    ) -> None:
        """Validate and save a subject IANA timezone."""
        self._require_initialized()
        self._validate_opaque_text(
            subject_id,
            field="subject_id",
            max_length=MAX_SUBJECT_ID_LENGTH,
        )
        self._validate_timezone_name(timezone)
        await self._state_repository.set_subject_timezone(subject_id, timezone)

    async def get_pending_baseline_candidate(
        self,
        subject_id: str,
        domain: str = "temporal",
    ) -> BaselineChangeCandidate | None:
        """Return the newest pending Baseline candidate."""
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
        return await self._state_repository.get_latest_pending_candidate(
            subject_id,
            normalized_domain,
        )

    async def confirm_baseline(
        self,
        subject_id: str,
        domain: str = "temporal",
    ) -> StateBaseline:
        """Confirm the newest pending Baseline candidate."""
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
        baseline = await self._state_repository.confirm_baseline(
            subject_id,
            normalized_domain,
            self._read_clock(),
        )
        self._telemetry.record(
            "baseline.confirmed",
            subject_id=subject_id,
            domain=normalized_domain,
            schema_version=1,
        )
        return baseline

    async def reject_baseline(
        self,
        subject_id: str,
        domain: str = "temporal",
    ) -> BaselineChangeCandidate:
        """Reject the newest pending Baseline candidate."""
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
        rejected = await self._state_repository.reject_baseline(
            subject_id,
            normalized_domain,
            self._read_clock(),
        )
        self._telemetry.record(
            "baseline.rejected",
            subject_id=subject_id,
            domain=normalized_domain,
            schema_version=1,
        )
        return rejected

    def _record_decision(
        self,
        subject_id: str,
        domain: str,
        decision: ProcessingDecision,
    ) -> None:
        if decision.new_fact is not None:
            event = (
                "fact.corrected"
                if decision.new_fact.source_type == "user_correction"
                else "fact.created"
            )
            self._telemetry.record(
                event,
                subject_id=subject_id,
                domain=domain,
                schema_version=1,
            )
        for _ in decision.superseded_fact_ids:
            self._telemetry.record(
                "fact.superseded",
                subject_id=subject_id,
                domain=domain,
                schema_version=1,
            )
        for _ in decision.revoked_fact_ids:
            self._telemetry.record(
                "fact.revoked",
                subject_id=subject_id,
                domain=domain,
                schema_version=1,
            )
        if decision.new_exception is not None:
            self._telemetry.record(
                "exception.created",
                subject_id=subject_id,
                domain=domain,
                schema_version=1,
            )
        for _ in decision.superseded_exception_ids:
            self._telemetry.record(
                "exception.superseded",
                subject_id=subject_id,
                domain=domain,
                schema_version=1,
            )
        for _ in decision.revoked_exception_ids:
            self._telemetry.record(
                "exception.revoked",
                subject_id=subject_id,
                domain=domain,
                schema_version=1,
            )
        if decision.baseline_candidate is not None:
            self._telemetry.record(
                "baseline.candidate",
                subject_id=subject_id,
                domain=domain,
                schema_version=1,
            )

    async def _effective_timezone(
        self,
        subject_id: str,
        fallback: str,
    ) -> str:
        saved = await self._state_repository.get_subject_timezone(subject_id)
        return saved or fallback

    @staticmethod
    def _validate_timezone_name(timezone: str) -> None:
        if not isinstance(timezone, str) or not timezone.strip():
            raise ObservationValidationError("timezone must be a non-empty IANA name")
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ObservationValidationError(
                f"Unknown IANA timezone: {timezone}"
            ) from exc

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
