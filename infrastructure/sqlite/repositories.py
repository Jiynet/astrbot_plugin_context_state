"""SQLite implementation of Observation persistence."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar, cast

import aiosqlite

from ...core.errors import (
    BaselineCandidateNotFoundError,
    ContextStateError,
    ObservationValidationError,
    PersistenceError,
    RepositoryNotInitializedError,
)
from ...core.models import (
    BaselineChangeCandidate,
    BaselineStatus,
    CandidateStatus,
    ExceptionStatus,
    ExpirationBasis,
    ExtractionMethod,
    FactStatus,
    Observation,
    ObservationSaveResult,
    ProcessingDecision,
    ProcessingStatus,
    SourceKind,
    StateAudit,
    StateBaseline,
    StateException,
    StateFact,
)
from .database import MIGRATIONS, Migration, SqliteDatabase

_T = TypeVar("_T")


class SqliteObservationRepository:
    """Persist Observations in an injected SQLite database file."""

    def __init__(
        self,
        path: Path | str,
        *,
        migrations: Sequence[Migration] = MIGRATIONS,
        busy_timeout_seconds: float = 5.0,
        max_write_attempts: int = 3,
        retry_delay_seconds: float = 0.05,
    ) -> None:
        """Create a repository without opening the database.

        Args:
            path: Database file path injected by the caller.
            migrations: Ordered migrations for the database.
            busy_timeout_seconds: SQLite busy timeout for each attempt.
            max_write_attempts: Maximum number of attempts for a locked write.
            retry_delay_seconds: Initial delay between locked-write retries.

        Raises:
            ValueError: If retry settings are invalid.
        """
        if max_write_attempts < 1:
            raise ValueError("max_write_attempts must be at least 1")
        if not math.isfinite(retry_delay_seconds) or retry_delay_seconds < 0:
            raise ValueError("retry_delay_seconds must be finite and nonnegative")
        self._max_write_attempts = max_write_attempts
        self._retry_delay_seconds = retry_delay_seconds
        self._database = SqliteDatabase(
            path,
            migrations=migrations,
            busy_timeout_seconds=busy_timeout_seconds,
        )

    @property
    def is_initialized(self) -> bool:
        """Return whether the underlying database is open."""
        return self._database.is_open

    async def initialize(self) -> None:
        """Open the database and apply migrations."""
        await self._database.initialize()

    async def close(self) -> None:
        """Close the database connection."""
        await self._database.close()

    async def list_pending_observations(self) -> list[Observation]:
        """Return pending Observations ordered by subject, domain, and time."""
        rows = await self._fetch_all(
            """
            SELECT *
            FROM observations
            WHERE processing_status = 'pending'
            ORDER BY subject_id, domain, observed_at, id
            """
        )
        return [self._decode_row(row) for row in rows]

    async def get_latest_processed_observed_at(
        self,
        subject_id: str,
        domain: str,
    ) -> datetime | None:
        """Return the newest processed Observation time for one subject/domain."""
        row = await self._fetch_one(
            """
            SELECT observed_at
            FROM observations
            WHERE subject_id = ?
              AND domain = ?
              AND processing_status = 'processed'
            ORDER BY observed_at DESC, id DESC
            LIMIT 1
            """,
            (subject_id, domain),
        )
        if row is None:
            return None
        return self._parse_datetime(cast(str, row["observed_at"]))

    async def save(self, observation: Observation) -> ObservationSaveResult:
        """Persist a normalized observation idempotently.

        Args:
            observation: Observation to store.

        Returns:
            The stored observation and whether this call inserted a new row.

        Raises:
            ObservationValidationError: If required persistence fields are absent.
            RepositoryNotInitializedError: If the repository is not open.
            PersistenceError: If SQLite cannot complete the write.
        """
        if not self._database.is_open:
            raise RepositoryNotInitializedError(
                "SQLite observation repository is not initialized or has been closed"
            )
        if observation.observed_at is None:
            raise ObservationValidationError(
                "observed_at must be set before repository persistence"
            )

        connection = self._database.connection
        values = self._to_row(observation)
        for attempt in range(self._max_write_attempts):
            try:
                await connection.execute("BEGIN IMMEDIATE")
                if observation.idempotency_key is not None:
                    existing = await self._find_by_idempotency_key(
                        connection,
                        observation.subject_id,
                        observation.idempotency_key,
                    )
                    if existing is not None:
                        await connection.commit()
                        return ObservationSaveResult(
                            observation=existing,
                            created=False,
                        )

                cursor = await connection.execute(
                    """
                    INSERT INTO observations (
                        id,
                        subject_id,
                        domain,
                        observation_type,
                        payload_json,
                        source_kind,
                        source_id,
                        observed_at,
                        occurred_at,
                        extraction_method,
                        extraction_confidence,
                        confidence,
                        raw_reference,
                        processing_status,
                        idempotency_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values,
                )
                await cursor.close()
                await connection.commit()
                return ObservationSaveResult(observation=observation, created=True)
            except asyncio.CancelledError:
                await self._safe_rollback(connection)
                raise
            except sqlite3.IntegrityError as exc:
                await self._safe_rollback(connection)
                existing = await self._find_conflict(
                    connection,
                    observation,
                )
                if existing is not None:
                    return ObservationSaveResult(
                        observation=existing,
                        created=False,
                    )
                raise PersistenceError(
                    "Observation violates a database integrity constraint"
                ) from exc
            except sqlite3.OperationalError as exc:
                await self._safe_rollback(connection)
                if (
                    self._is_locked_error(exc)
                    and attempt + 1 < self._max_write_attempts
                ):
                    await asyncio.sleep(self._retry_delay_seconds * (2**attempt))
                    continue
                raise PersistenceError(
                    "SQLite could not persist the Observation"
                ) from exc
            except Exception as exc:
                await self._safe_rollback(connection)
                raise PersistenceError(
                    "Unexpected failure while persisting the Observation"
                ) from exc

        raise PersistenceError("SQLite write retry limit was exhausted")

    async def list_active_facts(
        self,
        subject_id: str,
        domain: str,
    ) -> list[StateFact]:
        """Return active facts for a subject and domain.

        Args:
            subject_id: Subject whose facts are requested.
            domain: Domain to query.

        Returns:
            Active facts ordered by creation time and identifier.

        Raises:
            RepositoryNotInitializedError: If the repository is not open.
            PersistenceError: If the read fails or stored data is invalid.
        """
        if not self._database.is_open:
            raise RepositoryNotInitializedError(
                "SQLite observation repository is not initialized or has been closed"
            )
        try:
            cursor = await self._database.connection.execute(
                """
                SELECT *
                FROM state_facts
                WHERE subject_id = ? AND domain = ? AND status = 'active'
                ORDER BY created_at, id
                """,
                (subject_id, domain),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [self._decode_fact(row) for row in rows]
        except asyncio.CancelledError:
            raise
        except PersistenceError:
            raise
        except Exception as exc:
            raise PersistenceError("Unable to read active state facts") from exc

    async def apply_processing(
        self,
        observation_id: str,
        decision: ProcessingDecision | None,
    ) -> None:
        """Apply Fact, Audit, and Observation status changes atomically.

        Args:
            observation_id: Observation being finalized.
            decision: Domain transition, or None to reject the observation.

        Raises:
            RepositoryNotInitializedError: If the repository is not open.
            PersistenceError: If the transaction fails.
        """

        async def operation(connection: aiosqlite.Connection) -> None:
            cursor = await connection.execute(
                """
                SELECT subject_id, domain, processing_status
                FROM observations
                WHERE id = ?
                """,
                (observation_id,),
            )
            observation_row = await cursor.fetchone()
            await cursor.close()
            if observation_row is None:
                raise PersistenceError(f"Observation {observation_id!r} does not exist")
            if observation_row["processing_status"] != "pending":
                return
            subject_id = cast(str, observation_row["subject_id"])
            domain = cast(str, observation_row["domain"])
            if decision is None:
                await self._set_observation_status(
                    connection,
                    observation_id,
                    "rejected",
                )
                return
            await self._apply_decision_in_transaction(
                connection,
                subject_id,
                domain,
                decision,
                observation_id=observation_id,
            )
            await self._set_observation_status(
                connection,
                observation_id,
                "processed",
            )

        await self._write_transaction(operation)

    async def list_active_exceptions(
        self,
        subject_id: str,
        domain: str,
    ) -> list[StateException]:
        """Return active exceptions for a subject and domain."""
        rows = await self._fetch_all(
            """
            SELECT *
            FROM state_exceptions
            WHERE subject_id = ? AND domain = ? AND status = 'active'
            ORDER BY created_at, id
            """,
            (subject_id, domain),
        )
        return [self._decode_exception(row) for row in rows]

    async def list_active_baselines(
        self,
        subject_id: str,
        domain: str,
    ) -> list[StateBaseline]:
        """Return active Baseline versions for a subject and domain."""
        rows = await self._fetch_all(
            """
            SELECT *
            FROM state_baselines
            WHERE subject_id = ? AND domain = ? AND status = 'active'
            ORDER BY version DESC, id
            """,
            (subject_id, domain),
        )
        return [self._decode_baseline(row) for row in rows]

    async def get_subject_timezone(self, subject_id: str) -> str | None:
        """Return a saved subject timezone, if present."""
        row = await self._fetch_one(
            """
            SELECT timezone
            FROM subject_timezones
            WHERE subject_id = ?
            """,
            (subject_id,),
        )
        return cast(str, row["timezone"]) if row is not None else None

    async def set_subject_timezone(
        self,
        subject_id: str,
        timezone: str,
    ) -> None:
        """Persist one validated subject IANA timezone."""

        async def operation(connection: aiosqlite.Connection) -> None:
            cursor = await connection.execute(
                """
                INSERT INTO subject_timezones (
                    subject_id, timezone, updated_at
                ) VALUES (?, ?, ?)
                ON CONFLICT(subject_id) DO UPDATE SET
                    timezone = excluded.timezone,
                    updated_at = excluded.updated_at
                """,
                (
                    subject_id,
                    timezone,
                    self._serialize_datetime(datetime.now(UTC)),
                ),
            )
            await cursor.close()

        await self._write_transaction(operation)

    async def apply_correction(
        self,
        subject_id: str,
        domain: str,
        decision: ProcessingDecision,
    ) -> None:
        """Apply a correction decision atomically."""

        async def operation(connection: aiosqlite.Connection) -> None:
            await self._apply_decision_in_transaction(
                connection,
                subject_id,
                domain,
                decision,
                observation_id=None,
            )

        await self._write_transaction(operation)

    async def get_latest_pending_candidate(
        self,
        subject_id: str,
        domain: str,
    ) -> BaselineChangeCandidate | None:
        """Return the newest pending Baseline candidate."""
        row = await self._fetch_one(
            """
            SELECT *
            FROM baseline_change_candidates
            WHERE subject_id = ? AND domain = ? AND status = 'pending'
            ORDER BY generated_at DESC, rowid DESC
            LIMIT 1
            """,
            (subject_id, domain),
        )
        return self._decode_candidate(row) if row is not None else None

    async def confirm_baseline(
        self,
        subject_id: str,
        domain: str,
        confirmed_at: datetime,
    ) -> StateBaseline:
        """Confirm the newest pending candidate and create a new version."""

        async def operation(connection: aiosqlite.Connection) -> StateBaseline:
            candidate = await self._select_latest_pending_candidate(
                connection,
                subject_id,
                domain,
            )
            if candidate is None:
                raise BaselineCandidateNotFoundError(
                    "No pending Baseline candidate to confirm"
                )
            active = await self._select_active_baseline(
                connection,
                subject_id,
                domain,
            )
            version = await self._next_baseline_version(
                connection,
                subject_id,
                domain,
            )
            audits: list[StateAudit] = []
            supersedes_id: str | None = None
            if active is not None:
                superseded = replace(active, status="superseded")
                await self._set_entity_status(
                    connection,
                    table="state_baselines",
                    entity_id=active.id,
                    subject_id=subject_id,
                    domain=domain,
                    old_status="active",
                    new_status="superseded",
                )
                supersedes_id = active.id
                audits.append(
                    StateAudit(
                        id=f"audit:{candidate.id}:baseline-superseded:{active.id}",
                        subject_id=subject_id,
                        domain=domain,
                        object_type="state_baseline",
                        object_id=active.id,
                        action="superseded",
                        before=active.to_dict(),
                        after=superseded.to_dict(),
                        reason="Superseded by confirmed Baseline candidate",
                        source_observation_id=None,
                        actor="user",
                        occurred_at=confirmed_at,
                        effective_at=confirmed_at,
                    )
                )
            baseline = StateBaseline(
                id=f"baseline:{candidate.id}",
                subject_id=subject_id,
                domain=domain,
                value=dict(candidate.proposed_value),
                timezone=candidate.timezone,
                valid_from=confirmed_at,
                valid_to=None,
                version=version,
                status="active",
                source_observation_ids=candidate.evidence_ids,
                confirmed_at=confirmed_at,
                supersedes_baseline_id=supersedes_id,
            )
            await self._insert_baseline(connection, baseline)
            confirmed_candidate = replace(
                candidate,
                status="confirmed",
                confirmed_at=confirmed_at,
            )
            await self._set_candidate_status(
                connection,
                candidate.id,
                "confirmed",
                confirmed_at,
            )
            audits.extend(
                [
                    StateAudit(
                        id=f"audit:{candidate.id}:baseline-created",
                        subject_id=subject_id,
                        domain=domain,
                        object_type="state_baseline",
                        object_id=baseline.id,
                        action="created",
                        before=None,
                        after=baseline.to_dict(),
                        reason="User confirmed long-term Baseline change",
                        source_observation_id=None,
                        actor="user",
                        occurred_at=confirmed_at,
                        effective_at=confirmed_at,
                    ),
                    StateAudit(
                        id=f"audit:{candidate.id}:candidate-confirmed",
                        subject_id=subject_id,
                        domain=domain,
                        object_type="baseline_candidate",
                        object_id=candidate.id,
                        action="confirmed",
                        before=candidate.to_dict(),
                        after=confirmed_candidate.to_dict(),
                        reason="User confirmed Baseline change candidate",
                        source_observation_id=None,
                        actor="user",
                        occurred_at=confirmed_at,
                        effective_at=confirmed_at,
                    ),
                ]
            )
            for audit in audits:
                await self._insert_audit(connection, audit)
            return baseline

        return await self._write_transaction(operation)

    async def reject_baseline(
        self,
        subject_id: str,
        domain: str,
        rejected_at: datetime,
    ) -> BaselineChangeCandidate:
        """Reject the newest pending candidate without changing Baseline."""

        async def operation(
            connection: aiosqlite.Connection,
        ) -> BaselineChangeCandidate:
            candidate = await self._select_latest_pending_candidate(
                connection,
                subject_id,
                domain,
            )
            if candidate is None:
                raise BaselineCandidateNotFoundError(
                    "No pending Baseline candidate to reject"
                )
            rejected = replace(candidate, status="rejected")
            await self._set_candidate_status(
                connection,
                candidate.id,
                "rejected",
                rejected_at,
            )
            await self._insert_audit(
                connection,
                StateAudit(
                    id=f"audit:{candidate.id}:candidate-rejected",
                    subject_id=subject_id,
                    domain=domain,
                    object_type="baseline_candidate",
                    object_id=candidate.id,
                    action="rejected",
                    before=candidate.to_dict(),
                    after=rejected.to_dict(),
                    reason="User rejected Baseline change candidate",
                    source_observation_id=None,
                    actor="user",
                    occurred_at=rejected_at,
                    effective_at=rejected_at,
                ),
            )
            return rejected

        return await self._write_transaction(operation)

    async def list_audits(
        self,
        subject_id: str,
        domain: str,
        limit: int = 20,
    ) -> list[StateAudit]:
        """Return newest Audit entries for a subject and domain."""
        if limit < 1:
            return []
        rows = await self._fetch_all(
            """
            SELECT *
            FROM state_audits
            WHERE subject_id = ? AND domain = ?
            ORDER BY occurred_at DESC, rowid DESC
            LIMIT ?
            """,
            (subject_id, domain, limit),
        )
        return [self._decode_audit(row) for row in rows]

    async def _write_transaction(
        self,
        operation: Callable[[aiosqlite.Connection], Awaitable[_T]],
    ) -> _T:
        if not self._database.is_open:
            raise RepositoryNotInitializedError(
                "SQLite observation repository is not initialized or has been closed"
            )
        connection = self._database.connection
        for attempt in range(self._max_write_attempts):
            try:
                await connection.execute("BEGIN IMMEDIATE")
                result = await operation(connection)
                await connection.commit()
                return result
            except asyncio.CancelledError:
                await self._safe_rollback(connection)
                raise
            except sqlite3.OperationalError as exc:
                await self._safe_rollback(connection)
                if (
                    self._is_locked_error(exc)
                    and attempt + 1 < self._max_write_attempts
                ):
                    await asyncio.sleep(self._retry_delay_seconds * (2**attempt))
                    continue
                raise PersistenceError(
                    "SQLite could not complete the write transaction"
                ) from exc
            except sqlite3.IntegrityError as exc:
                await self._safe_rollback(connection)
                raise PersistenceError(
                    "Write violates a database integrity constraint"
                ) from exc
            except ContextStateError:
                await self._safe_rollback(connection)
                raise
            except Exception as exc:
                await self._safe_rollback(connection)
                raise PersistenceError(
                    "Unexpected failure during SQLite write transaction"
                ) from exc
        raise PersistenceError("SQLite write retry limit was exhausted")

    async def _fetch_all(
        self,
        sql: str,
        parameters: tuple[object, ...] = (),
    ) -> list[sqlite3.Row]:
        if not self._database.is_open:
            raise RepositoryNotInitializedError(
                "SQLite observation repository is not initialized or has been closed"
            )
        try:
            cursor = await self._database.connection.execute(sql, parameters)
            rows = await cursor.fetchall()
            await cursor.close()
            return list(rows)
        except Exception as exc:
            raise PersistenceError("Unable to read SQLite state") from exc

    async def _fetch_one(
        self,
        sql: str,
        parameters: tuple[object, ...] = (),
    ) -> sqlite3.Row | None:
        if not self._database.is_open:
            raise RepositoryNotInitializedError(
                "SQLite observation repository is not initialized or has been closed"
            )
        try:
            cursor = await self._database.connection.execute(sql, parameters)
            row = await cursor.fetchone()
            await cursor.close()
            return row
        except Exception as exc:
            raise PersistenceError("Unable to read SQLite state") from exc

    async def _apply_decision_in_transaction(
        self,
        connection: aiosqlite.Connection,
        subject_id: str,
        domain: str,
        decision: ProcessingDecision,
        *,
        observation_id: str | None,
    ) -> None:
        self._validate_decision(
            observation_id,
            subject_id,
            domain,
            decision,
        )
        for fact_id in decision.superseded_fact_ids:
            await self._set_entity_status(
                connection,
                table="state_facts",
                entity_id=fact_id,
                subject_id=subject_id,
                domain=domain,
                old_status="active",
                new_status="superseded",
            )
        for fact_id in decision.revoked_fact_ids:
            await self._set_entity_status(
                connection,
                table="state_facts",
                entity_id=fact_id,
                subject_id=subject_id,
                domain=domain,
                old_status="active",
                new_status="revoked",
            )
        for exception_id in decision.superseded_exception_ids:
            await self._set_entity_status(
                connection,
                table="state_exceptions",
                entity_id=exception_id,
                subject_id=subject_id,
                domain=domain,
                old_status="active",
                new_status="superseded",
            )
        for exception_id in decision.revoked_exception_ids:
            await self._set_entity_status(
                connection,
                table="state_exceptions",
                entity_id=exception_id,
                subject_id=subject_id,
                domain=domain,
                old_status="active",
                new_status="revoked",
            )
        if decision.new_exception is not None:
            await self._insert_exception(connection, decision.new_exception)
        if decision.baseline_candidate is not None:
            await self._insert_candidate(connection, decision.baseline_candidate)
        if decision.new_fact is not None:
            await self._insert_fact(connection, decision.new_fact)
        for audit in decision.audit_entries:
            await self._insert_audit(connection, audit)

    @staticmethod
    async def _set_entity_status(
        connection: aiosqlite.Connection,
        *,
        table: str,
        entity_id: str,
        subject_id: str,
        domain: str,
        old_status: str,
        new_status: str,
    ) -> None:
        # Table names are fixed internal identifiers, never caller input.
        cursor = await connection.execute(
            f"""
            UPDATE {table}
            SET status = ?
            WHERE id = ?
              AND subject_id = ?
              AND domain = ?
              AND status = ?
            """,
            (new_status, entity_id, subject_id, domain, old_status),
        )
        rowcount = cursor.rowcount
        await cursor.close()
        if rowcount != 1:
            raise PersistenceError(
                f"{entity_id!r} is not {old_status} for this subject/domain"
            )

    @staticmethod
    async def _select_latest_pending_candidate(
        connection: aiosqlite.Connection,
        subject_id: str,
        domain: str,
    ) -> BaselineChangeCandidate | None:
        cursor = await connection.execute(
            """
            SELECT *
            FROM baseline_change_candidates
            WHERE subject_id = ? AND domain = ? AND status = 'pending'
            ORDER BY generated_at DESC, rowid DESC
            LIMIT 1
            """,
            (subject_id, domain),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return SqliteObservationRepository._decode_candidate(row) if row else None

    @staticmethod
    async def _select_active_baseline(
        connection: aiosqlite.Connection,
        subject_id: str,
        domain: str,
    ) -> StateBaseline | None:
        cursor = await connection.execute(
            """
            SELECT *
            FROM state_baselines
            WHERE subject_id = ? AND domain = ? AND status = 'active'
            LIMIT 1
            """,
            (subject_id, domain),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return SqliteObservationRepository._decode_baseline(row) if row else None

    @staticmethod
    async def _next_baseline_version(
        connection: aiosqlite.Connection,
        subject_id: str,
        domain: str,
    ) -> int:
        cursor = await connection.execute(
            """
            SELECT COALESCE(MAX(version), 0) + 1
            FROM state_baselines
            WHERE subject_id = ? AND domain = ?
            """,
            (subject_id, domain),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row is not None else 1

    @staticmethod
    async def _set_candidate_status(
        connection: aiosqlite.Connection,
        candidate_id: str,
        status: CandidateStatus,
        confirmed_at: datetime,
    ) -> None:
        cursor = await connection.execute(
            """
            UPDATE baseline_change_candidates
            SET status = ?, confirmed_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (
                status,
                SqliteObservationRepository._serialize_datetime(confirmed_at),
                candidate_id,
            ),
        )
        rowcount = cursor.rowcount
        await cursor.close()
        if rowcount != 1:
            raise PersistenceError(f"Candidate {candidate_id!r} is no longer pending")

    async def _find_conflict(
        self,
        connection: aiosqlite.Connection,
        observation: Observation,
    ) -> Observation | None:
        if observation.idempotency_key is not None:
            existing = await self._find_by_idempotency_key(
                connection,
                observation.subject_id,
                observation.idempotency_key,
            )
            if existing is not None:
                return existing
        return await self._find_by_id(connection, observation.id)

    @staticmethod
    async def _find_by_idempotency_key(
        connection: aiosqlite.Connection,
        subject_id: str,
        idempotency_key: str,
    ) -> Observation | None:
        cursor = await connection.execute(
            """
            SELECT *
            FROM observations
            WHERE subject_id = ? AND idempotency_key = ?
            """,
            (subject_id, idempotency_key),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return SqliteObservationRepository._decode_row(row) if row else None

    @staticmethod
    async def _find_by_id(
        connection: aiosqlite.Connection,
        observation_id: str,
    ) -> Observation | None:
        cursor = await connection.execute(
            "SELECT * FROM observations WHERE id = ?",
            (observation_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return SqliteObservationRepository._decode_row(row) if row else None

    @staticmethod
    def _to_row(observation: Observation) -> tuple[Any, ...]:
        assert observation.observed_at is not None
        payload = json.dumps(
            observation.payload,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return (
            observation.id,
            observation.subject_id,
            observation.domain,
            observation.observation_type,
            payload,
            observation.source_kind,
            observation.source_id,
            SqliteObservationRepository._serialize_datetime(observation.observed_at),
            (
                SqliteObservationRepository._serialize_datetime(observation.occurred_at)
                if observation.occurred_at is not None
                else None
            ),
            observation.extraction_method,
            observation.extraction_confidence,
            observation.confidence,
            observation.raw_reference,
            observation.processing_status,
            observation.idempotency_key,
        )

    @staticmethod
    def _validate_decision(
        observation_id: str | None,
        subject_id: str,
        domain: str,
        decision: ProcessingDecision,
    ) -> None:
        superseded_facts = set(decision.superseded_fact_ids)
        revoked_facts = set(decision.revoked_fact_ids)
        superseded_exceptions = set(decision.superseded_exception_ids)
        revoked_exceptions = set(decision.revoked_exception_ids)
        if (
            len(superseded_facts) != len(decision.superseded_fact_ids)
            or len(revoked_facts) != len(decision.revoked_fact_ids)
            or len(superseded_exceptions) != len(decision.superseded_exception_ids)
            or len(revoked_exceptions) != len(decision.revoked_exception_ids)
        ):
            raise PersistenceError("Processing decision contains duplicate entity IDs")
        if (
            superseded_facts & revoked_facts
            or superseded_exceptions & revoked_exceptions
        ):
            raise PersistenceError("Entities cannot be both superseded and revoked")
        if decision.new_fact is not None:
            if (
                decision.new_fact.subject_id != subject_id
                or decision.new_fact.domain != domain
            ):
                raise PersistenceError(
                    "New fact subject/domain does not match Observation"
                )
            if decision.new_fact.status != "active":
                raise PersistenceError("New facts must be created with active status")
            supersedes = decision.new_fact.supersedes_fact_id
            if supersedes is not None and supersedes not in superseded_facts:
                raise PersistenceError(
                    "New fact supersedes a fact not included in the decision"
                )
        if decision.new_exception is not None:
            if (
                decision.new_exception.subject_id != subject_id
                or decision.new_exception.domain != domain
            ):
                raise PersistenceError(
                    "New exception subject/domain does not match context"
                )
            if decision.new_exception.status != "active":
                raise PersistenceError(
                    "New exceptions must be created with active status"
                )
        if decision.baseline_candidate is not None:
            if (
                decision.baseline_candidate.subject_id != subject_id
                or decision.baseline_candidate.domain != domain
            ):
                raise PersistenceError(
                    "Baseline candidate subject/domain does not match context"
                )
            if decision.baseline_candidate.status != "pending":
                raise PersistenceError(
                    "New Baseline candidates must have pending status"
                )

        new_fact_audit_ids = {
            audit.object_id
            for audit in decision.audit_entries
            if audit.action in {"created", "corrected"}
        }
        candidate_audit_ids = {
            audit.object_id
            for audit in decision.audit_entries
            if audit.action == "created"
        }
        superseded_audit_ids = {
            audit.object_id
            for audit in decision.audit_entries
            if audit.action in {"superseded", "corrected"}
        }
        revoked_audit_ids = {
            audit.object_id
            for audit in decision.audit_entries
            if audit.action in {"revoked", "corrected"}
        }
        if (
            decision.new_fact is not None
            and decision.new_fact.id not in new_fact_audit_ids
        ):
            raise PersistenceError("New fact is missing its Audit entry")
        if (
            decision.new_exception is not None
            and decision.new_exception.id not in new_fact_audit_ids
        ):
            raise PersistenceError("New exception is missing its Audit entry")
        if (
            decision.baseline_candidate is not None
            and decision.baseline_candidate.id not in candidate_audit_ids
        ):
            raise PersistenceError(
                "Baseline candidate is missing its created Audit entry"
            )
        if any(
            fact_id not in superseded_audit_ids
            for fact_id in superseded_facts | superseded_exceptions
        ):
            raise PersistenceError("Superseded entity is missing its Audit entry")
        if any(
            entity_id not in revoked_audit_ids
            for entity_id in revoked_facts | revoked_exceptions
        ):
            raise PersistenceError("Revoked entity is missing its Audit entry")
        for audit in decision.audit_entries:
            if audit.subject_id != subject_id or audit.domain != domain:
                raise PersistenceError(
                    "Audit subject/domain does not match Observation"
                )
            if observation_id is None and audit.source_observation_id is not None:
                raise PersistenceError(
                    "Correction Audit must not reference an Observation"
                )
            if (
                observation_id is not None
                and audit.source_observation_id is not None
                and audit.source_observation_id != observation_id
            ):
                raise PersistenceError(
                    "Audit source observation does not match processed Observation"
                )

    @staticmethod
    async def _set_observation_status(
        connection: aiosqlite.Connection,
        observation_id: str,
        status: str,
    ) -> None:
        cursor = await connection.execute(
            """
            UPDATE observations
            SET processing_status = ?
            WHERE id = ?
            """,
            (status, observation_id),
        )
        rowcount = cursor.rowcount
        await cursor.close()
        if rowcount != 1:
            raise PersistenceError(
                f"Unable to update Observation {observation_id!r} status"
            )

    @staticmethod
    async def _insert_fact(
        connection: aiosqlite.Connection,
        fact: StateFact,
    ) -> None:
        cursor = await connection.execute(
            """
            INSERT INTO state_facts (
                id,
                subject_id,
                domain,
                key,
                value_json,
                source_observation_id,
                source_type,
                confidence,
                valid_from,
                valid_to,
                created_at,
                status,
                created_by,
                supersedes_fact_id,
                expiration_basis
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fact.id,
                fact.subject_id,
                fact.domain,
                fact.key,
                json.dumps(
                    fact.value,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                fact.source_observation_id,
                fact.source_type,
                fact.confidence,
                SqliteObservationRepository._serialize_datetime(fact.valid_from),
                (
                    SqliteObservationRepository._serialize_datetime(fact.valid_to)
                    if fact.valid_to is not None
                    else None
                ),
                SqliteObservationRepository._serialize_datetime(fact.created_at),
                fact.status,
                fact.created_by,
                fact.supersedes_fact_id,
                fact.expiration_basis,
            ),
        )
        await cursor.close()

    @staticmethod
    async def _insert_exception(
        connection: aiosqlite.Connection,
        exception: StateException,
    ) -> None:
        cursor = await connection.execute(
            """
            INSERT INTO state_exceptions (
                id, subject_id, domain, key, value_json, valid_from, valid_to,
                status, source_observation_id, created_at,
                supersedes_exception_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                exception.id,
                exception.subject_id,
                exception.domain,
                exception.key,
                json.dumps(
                    exception.value,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                SqliteObservationRepository._serialize_datetime(exception.valid_from),
                SqliteObservationRepository._serialize_datetime(exception.valid_to),
                exception.status,
                exception.source_observation_id,
                SqliteObservationRepository._serialize_datetime(exception.created_at),
                exception.supersedes_exception_id,
            ),
        )
        await cursor.close()

    @staticmethod
    async def _insert_candidate(
        connection: aiosqlite.Connection,
        candidate: BaselineChangeCandidate,
    ) -> None:
        cursor = await connection.execute(
            """
            INSERT INTO baseline_change_candidates (
                id, subject_id, domain, proposed_value_json, timezone,
                proposed_valid_from, generated_at, evidence_ids_json,
                algorithm_version, status, confirmed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                candidate.id,
                candidate.subject_id,
                candidate.domain,
                json.dumps(
                    candidate.proposed_value,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                candidate.timezone,
                SqliteObservationRepository._serialize_datetime(
                    candidate.proposed_valid_from
                ),
                SqliteObservationRepository._serialize_datetime(candidate.generated_at),
                json.dumps(list(candidate.evidence_ids), ensure_ascii=False),
                candidate.algorithm_version,
                candidate.status,
                (
                    SqliteObservationRepository._serialize_datetime(
                        candidate.confirmed_at
                    )
                    if candidate.confirmed_at is not None
                    else None
                ),
            ),
        )
        await cursor.close()

    @staticmethod
    async def _insert_baseline(
        connection: aiosqlite.Connection,
        baseline: StateBaseline,
    ) -> None:
        cursor = await connection.execute(
            """
            INSERT INTO state_baselines (
                id, subject_id, domain, value_json, timezone, valid_from,
                valid_to, version, status, source_observation_ids_json,
                confirmed_at, supersedes_baseline_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                baseline.id,
                baseline.subject_id,
                baseline.domain,
                json.dumps(
                    baseline.value,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                baseline.timezone,
                SqliteObservationRepository._serialize_datetime(baseline.valid_from),
                (
                    SqliteObservationRepository._serialize_datetime(baseline.valid_to)
                    if baseline.valid_to is not None
                    else None
                ),
                baseline.version,
                baseline.status,
                json.dumps(
                    list(baseline.source_observation_ids),
                    ensure_ascii=False,
                ),
                (
                    SqliteObservationRepository._serialize_datetime(
                        baseline.confirmed_at
                    )
                    if baseline.confirmed_at is not None
                    else None
                ),
                baseline.supersedes_baseline_id,
            ),
        )
        await cursor.close()

    @staticmethod
    async def _insert_audit(
        connection: aiosqlite.Connection,
        audit: StateAudit,
    ) -> None:
        cursor = await connection.execute(
            """
            INSERT INTO state_audits (
                id,
                subject_id,
                domain,
                object_type,
                object_id,
                action,
                before_json,
                after_json,
                reason,
                source_observation_id,
                actor,
                occurred_at,
                effective_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                audit.id,
                audit.subject_id,
                audit.domain,
                audit.object_type,
                audit.object_id,
                audit.action,
                (
                    json.dumps(
                        audit.before,
                        ensure_ascii=False,
                        allow_nan=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if audit.before is not None
                    else None
                ),
                (
                    json.dumps(
                        audit.after,
                        ensure_ascii=False,
                        allow_nan=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if audit.after is not None
                    else None
                ),
                audit.reason,
                audit.source_observation_id,
                audit.actor,
                SqliteObservationRepository._serialize_datetime(audit.occurred_at),
                SqliteObservationRepository._serialize_datetime(audit.effective_at),
            ),
        )
        await cursor.close()

    @staticmethod
    def _serialize_datetime(value: datetime) -> str:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ObservationValidationError(
                "persisted datetimes must be timezone-aware"
            )
        return value.astimezone(UTC).isoformat(timespec="microseconds")

    @staticmethod
    def _decode_row(row: sqlite3.Row) -> Observation:
        payload = json.loads(cast(str, row["payload_json"]))
        return Observation(
            id=cast(str, row["id"]),
            subject_id=cast(str, row["subject_id"]),
            domain=cast(str, row["domain"]),
            observation_type=cast(str, row["observation_type"]),
            payload=cast(dict[str, Any], payload),
            source_kind=cast(SourceKind, row["source_kind"]),
            observed_at=SqliteObservationRepository._parse_datetime(
                cast(str, row["observed_at"])
            ),
            source_id=cast(str | None, row["source_id"]),
            occurred_at=(
                SqliteObservationRepository._parse_datetime(
                    cast(str, row["occurred_at"])
                )
                if row["occurred_at"] is not None
                else None
            ),
            extraction_method=cast(ExtractionMethod, row["extraction_method"]),
            extraction_confidence=cast(
                float | None,
                row["extraction_confidence"],
            ),
            confidence=cast(float | None, row["confidence"]),
            raw_reference=cast(str | None, row["raw_reference"]),
            processing_status=cast(ProcessingStatus, row["processing_status"]),
            idempotency_key=cast(str | None, row["idempotency_key"]),
        )

    @staticmethod
    def _decode_fact(row: sqlite3.Row) -> StateFact:
        value = json.loads(cast(str, row["value_json"]))
        return StateFact(
            id=cast(str, row["id"]),
            subject_id=cast(str, row["subject_id"]),
            domain=cast(str, row["domain"]),
            key=cast(str, row["key"]),
            value=cast(Any, value),
            source_observation_id=cast(str | None, row["source_observation_id"]),
            source_type=cast(str, row["source_type"]),
            confidence=cast(float | None, row["confidence"]),
            valid_from=SqliteObservationRepository._parse_datetime(
                cast(str, row["valid_from"])
            ),
            valid_to=(
                SqliteObservationRepository._parse_datetime(cast(str, row["valid_to"]))
                if row["valid_to"] is not None
                else None
            ),
            created_at=SqliteObservationRepository._parse_datetime(
                cast(str, row["created_at"])
            ),
            status=cast(FactStatus, row["status"]),
            created_by=cast(str | None, row["created_by"]),
            supersedes_fact_id=cast(str | None, row["supersedes_fact_id"]),
            expiration_basis=cast(
                ExpirationBasis | None,
                row["expiration_basis"],
            ),
        )

    @staticmethod
    def _decode_exception(row: sqlite3.Row) -> StateException:
        value = json.loads(cast(str, row["value_json"]))
        return StateException(
            id=cast(str, row["id"]),
            subject_id=cast(str, row["subject_id"]),
            domain=cast(str, row["domain"]),
            key=cast(str, row["key"]),
            value=cast(Any, value),
            valid_from=SqliteObservationRepository._parse_datetime(
                cast(str, row["valid_from"])
            ),
            valid_to=SqliteObservationRepository._parse_datetime(
                cast(str, row["valid_to"])
            ),
            status=cast(ExceptionStatus, row["status"]),
            source_observation_id=cast(
                str | None,
                row["source_observation_id"],
            ),
            created_at=SqliteObservationRepository._parse_datetime(
                cast(str, row["created_at"])
            ),
            supersedes_exception_id=cast(
                str | None,
                row["supersedes_exception_id"],
            ),
        )

    @staticmethod
    def _decode_baseline(row: sqlite3.Row) -> StateBaseline:
        value = json.loads(cast(str, row["value_json"]))
        source_ids = json.loads(cast(str, row["source_observation_ids_json"]))
        return StateBaseline(
            id=cast(str, row["id"]),
            subject_id=cast(str, row["subject_id"]),
            domain=cast(str, row["domain"]),
            value=cast(dict[str, Any], value),
            timezone=cast(str, row["timezone"]),
            valid_from=SqliteObservationRepository._parse_datetime(
                cast(str, row["valid_from"])
            ),
            valid_to=(
                SqliteObservationRepository._parse_datetime(cast(str, row["valid_to"]))
                if row["valid_to"] is not None
                else None
            ),
            version=int(row["version"]),
            status=cast(BaselineStatus, row["status"]),
            source_observation_ids=tuple(cast(list[str], source_ids)),
            confirmed_at=(
                SqliteObservationRepository._parse_datetime(
                    cast(str, row["confirmed_at"])
                )
                if row["confirmed_at"] is not None
                else None
            ),
            supersedes_baseline_id=cast(
                str | None,
                row["supersedes_baseline_id"],
            ),
        )

    @staticmethod
    def _decode_candidate(row: sqlite3.Row) -> BaselineChangeCandidate:
        proposed = json.loads(cast(str, row["proposed_value_json"]))
        evidence_ids = json.loads(cast(str, row["evidence_ids_json"]))
        return BaselineChangeCandidate(
            id=cast(str, row["id"]),
            subject_id=cast(str, row["subject_id"]),
            domain=cast(str, row["domain"]),
            proposed_value=cast(dict[str, Any], proposed),
            timezone=cast(str, row["timezone"]),
            proposed_valid_from=SqliteObservationRepository._parse_datetime(
                cast(str, row["proposed_valid_from"])
            ),
            generated_at=SqliteObservationRepository._parse_datetime(
                cast(str, row["generated_at"])
            ),
            evidence_ids=tuple(cast(list[str], evidence_ids)),
            algorithm_version=cast(str, row["algorithm_version"]),
            status=cast(CandidateStatus, row["status"]),
            confirmed_at=(
                SqliteObservationRepository._parse_datetime(
                    cast(str, row["confirmed_at"])
                )
                if row["confirmed_at"] is not None
                else None
            ),
        )

    @staticmethod
    def _decode_audit(row: sqlite3.Row) -> StateAudit:
        before = (
            json.loads(cast(str, row["before_json"]))
            if row["before_json"] is not None
            else None
        )
        after = (
            json.loads(cast(str, row["after_json"]))
            if row["after_json"] is not None
            else None
        )
        return StateAudit(
            id=cast(str, row["id"]),
            subject_id=cast(str, row["subject_id"]),
            domain=cast(str, row["domain"]),
            object_type=cast(str, row["object_type"]),
            object_id=cast(str, row["object_id"]),
            action=cast(Any, row["action"]),
            before=cast(dict[str, Any] | None, before),
            after=cast(dict[str, Any] | None, after),
            reason=cast(str, row["reason"]),
            source_observation_id=cast(
                str | None,
                row["source_observation_id"],
            ),
            actor=cast(str, row["actor"]),
            occurred_at=SqliteObservationRepository._parse_datetime(
                cast(str, row["occurred_at"])
            ),
            effective_at=SqliteObservationRepository._parse_datetime(
                cast(str, row["effective_at"])
            ),
        )

    @staticmethod
    def _parse_datetime(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise PersistenceError("Stored datetime is missing timezone information")
        return parsed.astimezone(UTC)

    @staticmethod
    def _is_locked_error(error: sqlite3.OperationalError) -> bool:
        message = str(error).lower()
        return "locked" in message or "busy" in message

    @staticmethod
    async def _safe_rollback(connection: aiosqlite.Connection) -> None:
        with suppress(sqlite3.Error):
            await connection.rollback()
