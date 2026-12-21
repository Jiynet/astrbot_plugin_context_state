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
    Observation,
    ObservationSaveResult,
    ProcessingStatus,
    SourceKind,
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
