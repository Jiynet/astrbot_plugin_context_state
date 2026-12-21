"""SQLite implementation of Observation persistence."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import aiosqlite

from ...core.errors import (
    ObservationValidationError,
    PersistenceError,
    RepositoryNotInitializedError,
)
from ...core.models import (
    ExtractionMethod,
    FactStatus,
    Observation,
    ObservationSaveResult,
    ProcessingDecision,
    ProcessingStatus,
    SourceKind,
    StateAudit,
    StateFact,
)
from .database import MIGRATIONS, Migration, SqliteDatabase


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
        if not self._database.is_open:
            raise RepositoryNotInitializedError(
                "SQLite observation repository is not initialized or has been closed"
            )
        connection = self._database.connection

        for attempt in range(self._max_write_attempts):
            try:
                await connection.execute("BEGIN IMMEDIATE")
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
                    raise PersistenceError(
                        f"Observation {observation_id!r} does not exist"
                    )

                if observation_row["processing_status"] != "pending":
                    await connection.commit()
                    return

                subject_id = cast(str, observation_row["subject_id"])
                domain = cast(str, observation_row["domain"])
                if decision is None:
                    await self._set_observation_status(
                        connection,
                        observation_id,
                        "rejected",
                    )
                    await connection.commit()
                    return

                self._validate_decision(
                    observation_id,
                    subject_id,
                    domain,
                    decision,
                )
                for fact_id in decision.superseded_fact_ids:
                    cursor = await connection.execute(
                        """
                        UPDATE state_facts
                        SET status = 'superseded'
                        WHERE id = ?
                          AND subject_id = ?
                          AND domain = ?
                          AND status = 'active'
                        """,
                        (fact_id, subject_id, domain),
                    )
                    rowcount = cursor.rowcount
                    await cursor.close()
                    if rowcount != 1:
                        raise PersistenceError(
                            f"Fact {fact_id!r} is not active for this subject/domain"
                        )

                if decision.new_fact is not None:
                    await self._insert_fact(connection, decision.new_fact)
                for audit in decision.audit_entries:
                    await self._insert_audit(connection, audit)

                await self._set_observation_status(
                    connection,
                    observation_id,
                    "processed",
                )
                await connection.commit()
                return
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
                    "SQLite could not apply Observation processing"
                ) from exc
            except PersistenceError:
                await self._safe_rollback(connection)
                raise
            except Exception as exc:
                await self._safe_rollback(connection)
                raise PersistenceError(
                    "Unexpected failure while applying Observation processing"
                ) from exc

        raise PersistenceError("SQLite write retry limit was exhausted")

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
        observation_id: str,
        subject_id: str,
        domain: str,
        decision: ProcessingDecision,
    ) -> None:
        if len(set(decision.superseded_fact_ids)) != len(decision.superseded_fact_ids):
            raise PersistenceError(
                "Processing decision contains duplicate superseded fact IDs"
            )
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
            if (
                supersedes is not None
                and supersedes not in decision.superseded_fact_ids
            ):
                raise PersistenceError(
                    "New fact supersedes a fact not included in the decision"
                )
        created_audit_ids = {
            audit.object_id
            for audit in decision.audit_entries
            if audit.action == "created"
        }
        superseded_audit_ids = {
            audit.object_id
            for audit in decision.audit_entries
            if audit.action in {"superseded", "revoked"}
        }
        if (
            decision.new_fact is not None
            and decision.new_fact.id not in created_audit_ids
        ):
            raise PersistenceError("New fact is missing its created Audit entry")
        if any(
            fact_id not in superseded_audit_ids
            for fact_id in decision.superseded_fact_ids
        ):
            raise PersistenceError("Superseded fact is missing its Audit entry")
        for audit in decision.audit_entries:
            if audit.subject_id != subject_id or audit.domain != domain:
                raise PersistenceError(
                    "Audit subject/domain does not match Observation"
                )
            if (
                audit.source_observation_id is not None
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
                supersedes_fact_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
