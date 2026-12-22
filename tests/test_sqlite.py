from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta, timezone

import pytest

from data.plugins.astrbot_plugin_context_state.core import (
    DatabaseInitializationError,
    MigrationError,
    Observation,
    PersistenceError,
    RepositoryNotInitializedError,
    SchemaVersionError,
)
from data.plugins.astrbot_plugin_context_state.infrastructure.sqlite import (
    MIGRATIONS,
    Migration,
    SqliteObservationRepository,
)


def make_observation(
    *,
    subject_id: str = "platform:user-1",
    observation_id: str = "obs-1",
    idempotency_key: str | None = "message-1",
    payload: dict | None = None,
    observed_at: datetime | None = None,
) -> Observation:
    return Observation(
        id=observation_id,
        subject_id=subject_id,
        domain="temporal",
        observation_type="sleep.started",
        payload=payload or {"state": "sleeping"},
        source_kind="user_expression",
        observed_at=observed_at or datetime(2026, 12, 21, tzinfo=UTC),
        idempotency_key=idempotency_key,
    )


def scalar(path, sql: str, parameters: tuple[object, ...] = ()):
    with sqlite3.connect(path) as connection:
        row = connection.execute(sql, parameters).fetchone()
    return row[0] if row else None


@pytest.mark.asyncio
async def test_migrations_are_repeatable_and_data_survives_reopen(tmp_path):
    path = tmp_path / "nested" / "state.sqlite3"
    repository = SqliteObservationRepository(path)
    await repository.initialize()
    await repository.initialize()

    assert scalar(path, "PRAGMA user_version") == 4
    assert (
        scalar(
            path,
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'table' AND name = 'observations'",
        )
        == 1
    )

    source_time = datetime(
        2026,
        12,
        21,
        8,
        tzinfo=timezone(timedelta(hours=8)),
    )
    saved = await repository.save(
        make_observation(observed_at=source_time, payload={"b": 2, "a": 1})
    )
    assert saved.created is True
    await repository.close()

    reopened = SqliteObservationRepository(path)
    await reopened.initialize()
    duplicate = await reopened.save(
        make_observation(
            observation_id="obs-duplicate",
            observed_at=source_time,
            payload={"state": "different"},
        )
    )

    assert duplicate.created is False
    assert duplicate.observation.id == "obs-1"
    assert duplicate.observation.observed_at == source_time.astimezone(UTC)
    assert duplicate.observation.payload == {"a": 1, "b": 2}
    assert scalar(path, "SELECT COUNT(*) FROM observations") == 1
    await reopened.close()


@pytest.mark.asyncio
async def test_failed_migration_rolls_back_schema_and_version(tmp_path):
    path = tmp_path / "state.sqlite3"
    migrations = (
        Migration(
            version=1,
            statements=(
                "CREATE TABLE partial_table (id TEXT PRIMARY KEY)",
                "THIS IS NOT VALID SQL",
            ),
        ),
    )
    repository = SqliteObservationRepository(path, migrations=migrations)

    with pytest.raises(MigrationError):
        await repository.initialize()

    assert repository.is_initialized is False
    assert scalar(path, "PRAGMA user_version") == 0
    assert (
        scalar(
            path,
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'table' AND name = 'partial_table'",
        )
        == 0
    )
    with pytest.raises(RepositoryNotInitializedError):
        await repository.save(make_observation())


@pytest.mark.asyncio
async def test_newer_database_schema_is_rejected(tmp_path):
    path = tmp_path / "state.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 5")
    repository = SqliteObservationRepository(path)

    with pytest.raises(SchemaVersionError):
        await repository.initialize()

    assert repository.is_initialized is False
    assert scalar(path, "PRAGMA user_version") == 5


@pytest.mark.asyncio
async def test_invalid_database_path_fails_initialization(tmp_path):
    not_a_directory = tmp_path / "file"
    not_a_directory.write_text("content", encoding="utf-8")
    repository = SqliteObservationRepository(not_a_directory / "state.sqlite3")

    with pytest.raises(DatabaseInitializationError):
        await repository.initialize()

    assert repository.is_initialized is False
    with pytest.raises(RepositoryNotInitializedError):
        await repository.save(make_observation())


@pytest.mark.asyncio
async def test_corrupt_database_file_is_not_reported_as_initialized(tmp_path):
    path = tmp_path / "corrupt.sqlite3"
    path.write_bytes(b"not a sqlite database")
    repository = SqliteObservationRepository(path)

    with pytest.raises(DatabaseInitializationError):
        await repository.initialize()

    assert repository.is_initialized is False
    with pytest.raises(RepositoryNotInitializedError):
        await repository.save(make_observation())


@pytest.mark.asyncio
async def test_duplicate_idempotency_key_is_subject_scoped(tmp_path):
    path = tmp_path / "state.sqlite3"
    repository = SqliteObservationRepository(path)
    await repository.initialize()

    first = await repository.save(make_observation())
    duplicate = await repository.save(
        make_observation(
            observation_id="obs-duplicate",
            payload={"state": "different"},
        )
    )
    other_subject = await repository.save(
        make_observation(
            subject_id="platform:user-2",
            observation_id="obs-other-user",
        )
    )
    no_key_one = await repository.save(
        make_observation(
            observation_id="obs-no-key-1",
            idempotency_key=None,
        )
    )
    no_key_two = await repository.save(
        make_observation(
            observation_id="obs-no-key-2",
            idempotency_key=None,
        )
    )

    assert first.created is True
    assert duplicate.created is False
    assert duplicate.observation.id == "obs-1"
    assert other_subject.created is True
    assert no_key_one.created is True
    assert no_key_two.created is True
    assert scalar(path, "SELECT COUNT(*) FROM observations") == 4
    await repository.close()


@pytest.mark.asyncio
async def test_locked_database_retries_then_fails_explicitly(tmp_path):
    path = tmp_path / "state.sqlite3"
    repository = SqliteObservationRepository(
        path,
        busy_timeout_seconds=0.01,
        max_write_attempts=2,
        retry_delay_seconds=0.01,
    )
    await repository.initialize()

    blocker = sqlite3.connect(path, timeout=0)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(PersistenceError):
            await repository.save(make_observation())
        blocker.rollback()
    finally:
        blocker.close()

    assert scalar(path, "SELECT COUNT(*) FROM observations") == 0
    await repository.close()


@pytest.mark.asyncio
async def test_locked_database_recovers_after_lock_release(tmp_path):
    path = tmp_path / "state.sqlite3"
    repository = SqliteObservationRepository(
        path,
        busy_timeout_seconds=0.02,
        max_write_attempts=5,
        retry_delay_seconds=0.03,
    )
    await repository.initialize()

    blocker = sqlite3.connect(path, timeout=0)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        save_task = asyncio.create_task(repository.save(make_observation()))
        await asyncio.sleep(0.03)
        blocker.rollback()
        blocker.close()
        blocker = None

        result = await asyncio.wait_for(save_task, timeout=1)
        assert result.created is True
    finally:
        if blocker is not None:
            blocker.rollback()
            blocker.close()

    assert scalar(path, "SELECT COUNT(*) FROM observations") == 1
    await repository.close()


@pytest.mark.asyncio
async def test_pending_schema_upgrade_creates_restorable_backup(tmp_path):
    path = tmp_path / "state.sqlite3"
    old_repository = SqliteObservationRepository(
        path,
        migrations=MIGRATIONS[:2],
    )
    await old_repository.initialize()
    await old_repository.save(make_observation())
    await old_repository.close()
    with sqlite3.connect(path) as legacy:
        legacy.execute(
            """
            INSERT INTO state_facts (
                id, subject_id, domain, key, value_json, source_type,
                valid_from, valid_to, created_at, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "fact:legacy",
                "platform:user-1",
                "temporal",
                "sleep",
                '"sleeping"',
                "user_expression",
                "2026-12-21T15:30:00+00:00",
                "2026-12-22T03:30:00+00:00",
                "2026-12-21T15:30:00+00:00",
                "active",
            ),
        )

    upgraded = SqliteObservationRepository(path)
    await upgraded.initialize()

    backup_path = path.with_name(f"{path.name}.pre-migration-v2.bak")
    assert backup_path.exists()
    with sqlite3.connect(backup_path) as backup:
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 2
        assert backup.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1
        assert (
            backup.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type = 'table' AND name = 'state_exceptions'"
            ).fetchone()[0]
            == 0
        )
    with sqlite3.connect(path) as current:
        assert current.execute("PRAGMA user_version").fetchone()[0] == 4
        assert current.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1
        assert (
            current.execute(
                "SELECT expiration_basis FROM state_facts WHERE id = 'fact:legacy'"
            ).fetchone()[0]
            == "default_ttl"
        )
        assert (
            current.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type = 'table' AND name = 'state_exceptions'"
            ).fetchone()[0]
            == 1
        )
    await upgraded.close()
