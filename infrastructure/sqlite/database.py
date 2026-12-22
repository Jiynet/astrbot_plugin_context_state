"""SQLite connection and schema migration management."""

from __future__ import annotations

import asyncio
import math
import sqlite3
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

from ...core.errors import (
    ContextStateError,
    DatabaseInitializationError,
    MigrationError,
    RepositoryNotInitializedError,
    SchemaVersionError,
)


@dataclass(frozen=True, slots=True)
class Migration:
    """One sequential SQLite schema migration."""

    version: int
    statements: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        statements=(
            """
            CREATE TABLE observations (
                id TEXT PRIMARY KEY,
                subject_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                observation_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                source_kind TEXT NOT NULL,
                source_id TEXT,
                observed_at TEXT NOT NULL,
                occurred_at TEXT,
                extraction_method TEXT NOT NULL,
                extraction_confidence REAL,
                confidence REAL,
                raw_reference TEXT,
                processing_status TEXT NOT NULL CHECK (
                    processing_status IN (
                        'pending',
                        'processed',
                        'rejected',
                        'failed'
                    )
                ),
                idempotency_key TEXT,
                UNIQUE (subject_id, idempotency_key)
            )
            """,
            """
            CREATE INDEX idx_observations_subject_observed_at
            ON observations (subject_id, observed_at)
            """,
        ),
    ),
    Migration(
        version=2,
        statements=(
            """
            CREATE TABLE state_facts (
                id TEXT PRIMARY KEY,
                subject_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                key TEXT NOT NULL,
                value_json TEXT NOT NULL,
                source_observation_id TEXT REFERENCES observations(id)
                    ON DELETE SET NULL,
                source_type TEXT NOT NULL,
                confidence REAL,
                valid_from TEXT NOT NULL,
                valid_to TEXT,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('active', 'superseded', 'revoked')
                ),
                created_by TEXT,
                supersedes_fact_id TEXT REFERENCES state_facts(id)
                    ON DELETE SET NULL
            )
            """,
            """
            CREATE UNIQUE INDEX idx_state_facts_source_observation
            ON state_facts (source_observation_id)
            WHERE source_observation_id IS NOT NULL
            """,
            """
            CREATE INDEX idx_state_facts_lookup
            ON state_facts (subject_id, domain, status, valid_from, valid_to)
            """,
            """
            CREATE TABLE state_audits (
                id TEXT PRIMARY KEY,
                subject_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                object_type TEXT NOT NULL,
                object_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK (
                    action IN (
                        'created',
                        'superseded',
                        'revoked',
                        'corrected',
                        'confirmed'
                    )
                ),
                before_json TEXT,
                after_json TEXT,
                reason TEXT NOT NULL,
                source_observation_id TEXT REFERENCES observations(id)
                    ON DELETE SET NULL,
                actor TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                effective_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX idx_state_audits_lookup
            ON state_audits (subject_id, domain, occurred_at)
            """,
        ),
    ),
    Migration(
        version=3,
        statements=(
            "DROP INDEX IF EXISTS idx_state_audits_lookup",
            "ALTER TABLE state_audits RENAME TO state_audits_v2",
            """
            CREATE TABLE state_audits (
                id TEXT PRIMARY KEY,
                subject_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                object_type TEXT NOT NULL,
                object_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK (
                    action IN (
                        'created',
                        'superseded',
                        'revoked',
                        'corrected',
                        'confirmed',
                        'rejected'
                    )
                ),
                before_json TEXT,
                after_json TEXT,
                reason TEXT NOT NULL,
                source_observation_id TEXT REFERENCES observations(id)
                    ON DELETE SET NULL,
                actor TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                effective_at TEXT NOT NULL
            )
            """,
            """
            INSERT INTO state_audits (
                id, subject_id, domain, object_type, object_id, action,
                before_json, after_json, reason, source_observation_id,
                actor, occurred_at, effective_at
            )
            SELECT
                id, subject_id, domain, object_type, object_id, action,
                before_json, after_json, reason, source_observation_id,
                actor, occurred_at, effective_at
            FROM state_audits_v2
            """,
            "DROP TABLE state_audits_v2",
            """
            CREATE INDEX idx_state_audits_lookup
            ON state_audits (subject_id, domain, occurred_at)
            """,
            """
            CREATE TABLE subject_timezones (
                subject_id TEXT PRIMARY KEY,
                timezone TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE state_exceptions (
                id TEXT PRIMARY KEY,
                subject_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                key TEXT NOT NULL,
                value_json TEXT NOT NULL,
                valid_from TEXT NOT NULL,
                valid_to TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('active', 'superseded', 'revoked')
                ),
                source_observation_id TEXT REFERENCES observations(id)
                    ON DELETE SET NULL,
                created_at TEXT NOT NULL,
                supersedes_exception_id TEXT REFERENCES state_exceptions(id)
                    ON DELETE SET NULL
            )
            """,
            """
            CREATE UNIQUE INDEX idx_state_exceptions_source_observation
            ON state_exceptions (source_observation_id)
            WHERE source_observation_id IS NOT NULL
            """,
            """
            CREATE INDEX idx_state_exceptions_lookup
            ON state_exceptions (
                subject_id, domain, status, valid_from, valid_to
            )
            """,
            """
            CREATE TABLE state_baselines (
                id TEXT PRIMARY KEY,
                subject_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                value_json TEXT NOT NULL,
                timezone TEXT NOT NULL,
                valid_from TEXT NOT NULL,
                valid_to TEXT,
                version INTEGER NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('active', 'superseded', 'revoked')
                ),
                source_observation_ids_json TEXT NOT NULL,
                confirmed_at TEXT,
                supersedes_baseline_id TEXT REFERENCES state_baselines(id)
                    ON DELETE SET NULL,
                UNIQUE (subject_id, domain, version)
            )
            """,
            """
            CREATE UNIQUE INDEX idx_state_baselines_one_active
            ON state_baselines (subject_id, domain)
            WHERE status = 'active'
            """,
            """
            CREATE TABLE baseline_change_candidates (
                id TEXT PRIMARY KEY,
                subject_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                proposed_value_json TEXT NOT NULL,
                timezone TEXT NOT NULL,
                proposed_valid_from TEXT NOT NULL,
                generated_at TEXT NOT NULL,
                evidence_ids_json TEXT NOT NULL,
                algorithm_version TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('pending', 'confirmed', 'rejected', 'expired')
                ),
                confirmed_at TEXT
            )
            """,
            """
            CREATE INDEX idx_baseline_candidates_lookup
            ON baseline_change_candidates (
                subject_id, domain, status, generated_at
            )
            """,
        ),
    ),
    Migration(
        version=4,
        statements=(
            """
            ALTER TABLE state_facts
            ADD COLUMN expiration_basis TEXT CHECK (
                expiration_basis IN (
                    'explicit',
                    'baseline_schedule',
                    'default_ttl'
                )
            )
            """,
            """
            UPDATE state_facts
            SET expiration_basis = 'default_ttl'
            WHERE valid_to IS NOT NULL
            """,
        ),
    ),
)


class SqliteDatabase:
    """Manage an async SQLite connection and its ordered migrations."""

    def __init__(
        self,
        path: Path | str,
        *,
        migrations: Sequence[Migration] = MIGRATIONS,
        busy_timeout_seconds: float = 5.0,
    ) -> None:
        """Create a database manager without performing I/O.

        Args:
            path: Database file path injected by the caller.
            migrations: Ordered migrations available to this database.
            busy_timeout_seconds: SQLite busy timeout for lock waits.

        Raises:
            ValueError: If the timeout is invalid.
        """
        if not math.isfinite(busy_timeout_seconds) or busy_timeout_seconds <= 0:
            raise ValueError("busy_timeout_seconds must be finite and positive")
        self._path = Path(path)
        self._migrations = tuple(migrations)
        self._busy_timeout_seconds = busy_timeout_seconds
        self._connection: aiosqlite.Connection | None = None

    @property
    def connection(self) -> aiosqlite.Connection:
        """Return the open connection.

        Returns:
            The active aiosqlite connection.

        Raises:
            RepositoryNotInitializedError: If the database is not open.
        """
        if self._connection is None:
            raise RepositoryNotInitializedError(
                "SQLite database is not initialized or has been closed"
            )
        return self._connection

    @property
    def is_open(self) -> bool:
        """Return whether the database has an active connection."""
        return self._connection is not None

    async def initialize(self) -> None:
        """Open the database and apply pending migrations.

        Calls on an already open instance verify and apply migrations without
        replacing the active connection.

        Raises:
            DatabaseInitializationError: If the file or connection cannot open.
            MigrationError: If a migration fails.
            SchemaVersionError: If the database is newer than this code.
        """
        if self._connection is not None:
            await self._apply_migrations(self._connection)
            return

        try:
            await asyncio.to_thread(
                self._path.parent.mkdir,
                parents=True,
                exist_ok=True,
            )
            await asyncio.to_thread(self._prepare_migration_backup)
        except (OSError, sqlite3.Error) as exc:
            raise DatabaseInitializationError(
                f"Unable to prepare SQLite database or migration backup: {self._path}"
            ) from exc

        connection: aiosqlite.Connection | None = None
        try:
            connection = await aiosqlite.connect(
                str(self._path),
                timeout=self._busy_timeout_seconds,
                isolation_level=None,
            )
            self._connection = connection
            await self._configure_connection(connection)
            await self._apply_migrations(connection)
        except ContextStateError:
            await self._discard_connection()
            raise
        except (OSError, sqlite3.Error) as exc:
            await self._discard_connection()
            raise DatabaseInitializationError(
                f"Unable to initialize SQLite database at {self._path}"
            ) from exc

    async def close(self) -> None:
        """Close the connection if it is open."""
        connection = self._connection
        self._connection = None
        if connection is not None:
            await connection.close()

    async def _configure_connection(
        self,
        connection: aiosqlite.Connection,
    ) -> None:
        connection.row_factory = aiosqlite.Row
        busy_timeout_ms = max(1, int(self._busy_timeout_seconds * 1000))
        cursor = await connection.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
        await cursor.close()
        cursor = await connection.execute("PRAGMA foreign_keys = ON")
        await cursor.close()
        cursor = await connection.execute("PRAGMA journal_mode = WAL")
        await cursor.fetchone()
        await cursor.close()

    def _prepare_migration_backup(self) -> None:
        if not self._path.exists() or self._path.stat().st_size == 0:
            return
        latest_version = self._migrations[-1].version if self._migrations else 0
        source = sqlite3.connect(self._path)
        try:
            row = source.execute("PRAGMA user_version").fetchone()
            current_version = int(row[0]) if row is not None else 0
            if current_version >= latest_version:
                return
            backup_path = self._path.with_name(
                f"{self._path.name}.pre-migration-v{current_version}.bak"
            )
            destination = sqlite3.connect(backup_path)
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()

    async def _apply_migrations(
        self,
        connection: aiosqlite.Connection,
    ) -> None:
        self._validate_migrations()
        latest_version = self._migrations[-1].version if self._migrations else 0
        current_version = await self._get_user_version(connection)
        if current_version > latest_version:
            raise SchemaVersionError(
                f"Database schema version {current_version} is newer than "
                f"supported version {latest_version}"
            )

        for migration in self._migrations:
            if migration.version <= current_version:
                continue
            try:
                await connection.execute("BEGIN IMMEDIATE")
                for statement in migration.statements:
                    cursor = await connection.execute(statement)
                    await cursor.close()
                cursor = await connection.execute(
                    f"PRAGMA user_version = {migration.version:d}"
                )
                await cursor.close()
                await connection.commit()
            except asyncio.CancelledError:
                await self._safe_rollback(connection)
                raise
            except Exception as exc:
                await self._safe_rollback(connection)
                raise MigrationError(
                    f"Migration version {migration.version} failed"
                ) from exc
            current_version = migration.version

    def _validate_migrations(self) -> None:
        versions = [migration.version for migration in self._migrations]
        expected = list(range(1, len(versions) + 1))
        if versions != expected:
            raise MigrationError("Migrations must be sequential starting at version 1")

    @staticmethod
    async def _get_user_version(connection: aiosqlite.Connection) -> int:
        cursor = await connection.execute("PRAGMA user_version")
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return 0
        return int(row[0])

    @staticmethod
    async def _safe_rollback(connection: aiosqlite.Connection) -> None:
        with suppress(sqlite3.Error):
            await connection.rollback()

    async def _discard_connection(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is not None:
            with suppress(Exception):
                await connection.close()
