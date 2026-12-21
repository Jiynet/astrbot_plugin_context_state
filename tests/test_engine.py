from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from data.plugins.astrbot_plugin_context_state.core import (
    ClockError,
    ContextStateEngine,
    EngineNotInitializedError,
    Observation,
    ObservationSaveResult,
    ObservationValidationError,
    RepositoryNotInitializedError,
)
from data.plugins.astrbot_plugin_context_state.infrastructure.sqlite import (
    SqliteObservationRepository,
)


class FixedClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


class BrokenClock:
    def now(self) -> datetime:
        raise RuntimeError("clock unavailable")


class NaiveClock:
    def now(self) -> datetime:
        return datetime(2026, 12, 21, 12, 0)


def make_observation(
    *,
    subject_id: str = "platform:user-1",
    observation_id: str = "obs-1",
    idempotency_key: str | None = "message-1",
    payload: dict | None = None,
    observed_at: datetime | None = None,
    occurred_at: datetime | None = None,
) -> Observation:
    return Observation(
        id=observation_id,
        subject_id=subject_id,
        domain="temporal",
        observation_type="sleep.started",
        payload=payload or {"state": "sleeping"},
        source_kind="user_expression",
        source_id="message-1",
        observed_at=observed_at,
        occurred_at=occurred_at,
        confidence=0.8,
        extraction_confidence=0.9,
        raw_reference="platform:message-1",
        idempotency_key=idempotency_key,
    )


def read_rows(path: Path) -> list[dict[str, object]]:
    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT id, subject_id, payload_json, observed_at, occurred_at
            FROM observations
            ORDER BY rowid
            """
        ).fetchall()
    return [dict(row) for row in rows]


@pytest.mark.asyncio
async def test_observe_normalizes_persists_and_deduplicates(tmp_path):
    clock_time = datetime(2026, 12, 21, 0, 0, tzinfo=UTC)
    clock = FixedClock(clock_time)
    repository = SqliteObservationRepository(tmp_path / "state.sqlite3")
    engine = ContextStateEngine(repository, clock)
    await engine.initialize()

    source_time = datetime(
        2026,
        12,
        21,
        8,
        30,
        tzinfo=timezone(timedelta(hours=8)),
    )
    observation = make_observation(
        occurred_at=source_time,
        payload={"b": 2, "a": 1},
    )
    observation = replace(
        observation,
        domain=" Temporal ",
        observation_type=" Sleep.Started ",
    )

    first = await engine.observe(observation.subject_id, observation)
    duplicate = await engine.observe(
        observation.subject_id,
        replace(
            observation,
            id="obs-duplicate",
            payload={"state": "different"},
            observed_at=clock_time + timedelta(minutes=5),
        ),
    )

    assert first.created is True
    assert first.observation.domain == "temporal"
    assert first.observation.observation_type == "sleep.started"
    assert first.observation.observed_at == clock_time
    assert first.observation.occurred_at == source_time.astimezone(UTC)
    assert first.observation.payload == {"a": 1, "b": 2}
    assert duplicate.created is False
    assert duplicate.observation.id == "obs-1"
    assert duplicate.observation.payload == {"a": 1, "b": 2}

    rows = read_rows(tmp_path / "state.sqlite3")
    assert len(rows) == 1
    assert rows[0]["id"] == "obs-1"
    assert json.loads(str(rows[0]["payload_json"])) == {"a": 1, "b": 2}
    assert rows[0]["observed_at"] == "2026-12-21T00:00:00.000000+00:00"
    assert rows[0]["occurred_at"] == "2026-12-21T00:30:00.000000+00:00"

    await engine.close()


@pytest.mark.asyncio
async def test_invalid_observations_are_rejected_without_persistence(tmp_path):
    repository = SqliteObservationRepository(tmp_path / "state.sqlite3")
    engine = ContextStateEngine(
        repository,
        FixedClock(datetime(2026, 12, 21, tzinfo=UTC)),
    )
    await engine.initialize()
    base = make_observation(observed_at=datetime(2026, 12, 21, tzinfo=UTC))

    invalid_calls = [
        ("wrong-subject", "other:user", base),
        (base.subject_id, base.subject_id, replace(base, domain=" ")),
        (base.subject_id, base.subject_id, replace(base, id=" ")),
        (
            base.subject_id,
            base.subject_id,
            replace(base, observed_at=datetime(2026, 12, 21)),
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, occurred_at=datetime(2026, 12, 21)),
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, payload={"bad": object()}),
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, payload={"bad": float("nan")}),
        ),
        (base.subject_id, base.subject_id, replace(base, confidence=1.1)),
        (
            base.subject_id,
            base.subject_id,
            replace(base, extraction_confidence=-0.1),
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, processing_status="processed"),
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, source_kind="unexpected"),
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, source_kind=123),  # type: ignore[arg-type]
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, extraction_method="manual"),
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, extraction_method=None),  # type: ignore[arg-type]
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, idempotency_key=" "),
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, raw_reference="bad\x00reference"),
        ),
        (
            "x" * 513,
            "x" * 513,
            replace(base, subject_id="x" * 513),
        ),
        (
            base.subject_id,
            base.subject_id,
            replace(base, id="x" * 129),
        ),
    ]

    for call_subject, observation_subject, observation in invalid_calls:
        observation = replace(observation, subject_id=observation_subject)
        with pytest.raises(ObservationValidationError):
            await engine.observe(call_subject, observation)

    with sqlite3.connect(tmp_path / "state.sqlite3") as connection:
        count = connection.execute("SELECT COUNT(*) FROM observations").fetchone()
    assert count == (0,)
    await engine.close()


@pytest.mark.asyncio
async def test_engine_and_repository_lifecycle_errors(tmp_path):
    path = tmp_path / "state.sqlite3"
    repository = SqliteObservationRepository(path)
    engine = ContextStateEngine(
        repository,
        FixedClock(datetime(2026, 12, 21, tzinfo=UTC)),
    )
    observation = make_observation(observed_at=datetime(2026, 12, 21, tzinfo=UTC))

    with pytest.raises(EngineNotInitializedError):
        await engine.observe(observation.subject_id, observation)
    with pytest.raises(RepositoryNotInitializedError):
        await repository.save(observation)

    await engine.initialize()
    await engine.close()

    with pytest.raises(EngineNotInitializedError):
        await engine.observe(observation.subject_id, observation)
    with pytest.raises(RepositoryNotInitializedError):
        await repository.save(observation)


@pytest.mark.asyncio
@pytest.mark.parametrize("clock", [NaiveClock(), BrokenClock()])
async def test_clock_failures_are_explicit(tmp_path, clock):
    repository = SqliteObservationRepository(tmp_path / "state.sqlite3")
    engine = ContextStateEngine(repository, clock)
    await engine.initialize()

    observation = make_observation()
    with pytest.raises(ClockError):
        await engine.observe(observation.subject_id, observation)

    with sqlite3.connect(tmp_path / "state.sqlite3") as connection:
        count = connection.execute("SELECT COUNT(*) FROM observations").fetchone()
    assert count == (0,)
    await engine.close()


@pytest.mark.asyncio
async def test_same_subject_concurrent_observations_keep_call_order(tmp_path):
    path = tmp_path / "state.sqlite3"
    repository = SqliteObservationRepository(path)
    engine = ContextStateEngine(
        repository,
        FixedClock(datetime(2026, 12, 21, tzinfo=UTC)),
    )
    await engine.initialize()

    tasks = [
        asyncio.create_task(
            engine.observe(
                "platform:user-1",
                make_observation(
                    observation_id=f"obs-{index}",
                    idempotency_key=f"message-{index}",
                    payload={"sequence": index},
                ),
            )
        )
        for index in range(20)
    ]
    results = await asyncio.gather(*tasks)
    assert all(result.created for result in results)
    await engine.close()

    rows = read_rows(path)
    assert [json.loads(str(row["payload_json"]))["sequence"] for row in rows] == list(
        range(20)
    )


class SubjectBarrierRepository:
    def __init__(self, subjects: tuple[str, str]) -> None:
        self._events = {subject: asyncio.Event() for subject in subjects}

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def save(self, observation: Observation) -> ObservationSaveResult:
        event = self._events[observation.subject_id]
        event.set()
        other_events = [
            candidate
            for subject, candidate in self._events.items()
            if subject != observation.subject_id
        ]
        await asyncio.wait_for(other_events[0].wait(), timeout=1)
        return ObservationSaveResult(observation=observation, created=True)


@pytest.mark.asyncio
async def test_different_subjects_do_not_share_a_write_lock():
    subjects = ("platform:user-1", "platform:user-2")
    repository = SubjectBarrierRepository(subjects)
    engine = ContextStateEngine(
        repository,
        FixedClock(datetime(2026, 12, 21, tzinfo=UTC)),
    )
    await engine.initialize()

    observations = [
        make_observation(
            subject_id=subject,
            observation_id=f"obs-{index}",
            idempotency_key=f"message-{index}",
        )
        for index, subject in enumerate(subjects)
    ]
    results = await asyncio.wait_for(
        asyncio.gather(*(engine.observe(obs.subject_id, obs) for obs in observations)),
        timeout=1,
    )

    assert all(result.created for result in results)
    await engine.close()


def test_core_and_infrastructure_do_not_import_astrbot():
    plugin_root = Path(__file__).resolve().parents[1]
    forbidden_imports: list[tuple[Path, int, str]] = []

    for directory in ("core", "domains", "infrastructure"):
        for path in sorted((plugin_root / directory).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                else:
                    continue
                for name in names:
                    if name == "astrbot" or name.startswith("astrbot."):
                        forbidden_imports.append((path, node.lineno, name))

    assert forbidden_imports == []
