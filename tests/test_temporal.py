from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from data.plugins.astrbot_plugin_context_state.core import (
    ContextStateEngine,
    Observation,
    PersistenceError,
    ProcessingDecision,
    StateAudit,
    StateFact,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal import (
    TemporalDomainProcessor,
    TemporalExtractor,
    TemporalResolver,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal.models import (
    AWAKE,
    DOMAIN,
    SLEEP_STARTED,
    WORK_ENDED,
    WORK_STARTED,
)
from data.plugins.astrbot_plugin_context_state.infrastructure.sqlite import (
    SqliteObservationRepository,
)


class MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


def make_engine(
    path: Path,
    clock: MutableClock,
) -> tuple[ContextStateEngine, SqliteObservationRepository]:
    repository = SqliteObservationRepository(path)
    engine = ContextStateEngine(
        repository,
        clock,
        processors={DOMAIN: TemporalDomainProcessor()},
        resolvers={DOMAIN: TemporalResolver()},
    )
    return engine, repository


def scalar(path: Path, sql: str, parameters: tuple[object, ...] = ()):
    with sqlite3.connect(path) as connection:
        row = connection.execute(sql, parameters).fetchone()
    return row[0] if row else None


def rows(
    path: Path, sql: str, parameters: tuple[object, ...] = ()
) -> list[sqlite3.Row]:
    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(sql, parameters).fetchall()


def test_extractor_matches_explicit_events_and_rejects_ambiguous_text():
    extractor = TemporalExtractor()

    sleep = extractor.extract(
        " 我睡了！ ",
        subject_id="platform:user-1",
        observation_id="obs-sleep",
        source_id="message-1",
        idempotency_key="platform:user-1:message-1",
    )
    awake = extractor.extract(
        "我醒了",
        subject_id="platform:user-1",
        observation_id="obs-awake",
    )
    work_start = extractor.extract(
        "我开始工作了。",
        subject_id="platform:user-1",
        observation_id="obs-work-start",
    )
    work_end = extractor.extract(
        "我下班了",
        subject_id="platform:user-1",
        observation_id="obs-work-end",
    )

    assert sleep is not None
    assert sleep.observation_type == SLEEP_STARTED
    assert sleep.payload == {"event": SLEEP_STARTED}
    assert sleep.source_kind == "user_expression"
    assert sleep.extraction_method == "rule"
    assert sleep.idempotency_key == "platform:user-1:message-1"
    assert awake is not None and awake.observation_type == AWAKE
    assert work_start is not None and work_start.observation_type == WORK_STARTED
    assert work_end is not None and work_end.observation_type == WORK_ENDED

    for ambiguous in (
        "我可能睡了",
        "我睡了吗",
        "晚安",
        "今天好累",
        "",
    ):
        assert (
            extractor.extract(
                ambiguous,
                subject_id="platform:user-1",
                observation_id="obs-none",
            )
            is None
        )


@pytest.mark.asyncio
async def test_sleep_awake_chain_persists_facts_audits_and_snapshot(tmp_path):
    path = tmp_path / "state.sqlite3"
    sleep_time = datetime(2026, 12, 21, 15, 30, tzinfo=UTC)
    clock = MutableClock(sleep_time)
    engine, repository = make_engine(path, clock)
    await engine.initialize()
    extractor = TemporalExtractor()
    subject_id = "platform:user-1"

    sleep_observation = extractor.extract(
        "我睡了",
        subject_id=subject_id,
        observation_id="obs-sleep",
        idempotency_key="message-sleep",
        observed_at=sleep_time,
    )
    assert sleep_observation is not None
    sleep_result = await engine.observe(
        subject_id,
        sleep_observation,
        timezone="Asia/Shanghai",
    )
    assert sleep_result.created is True
    assert sleep_result.observation.processing_status == "processed"

    active = await repository.list_active_facts(subject_id, DOMAIN)
    assert len(active) == 1
    sleep_fact = active[0]
    assert sleep_fact.id == "fact:obs-sleep"
    assert sleep_fact.key == "sleep"
    assert sleep_fact.value == "sleeping"
    assert sleep_fact.valid_from == sleep_time
    assert sleep_fact.valid_to == sleep_time + timedelta(hours=12)
    assert sleep_fact.expiration_basis == "default_ttl"

    duplicate = await engine.observe(
        subject_id,
        extractor.extract(
            "我睡了",
            subject_id=subject_id,
            observation_id="obs-sleep-duplicate",
            idempotency_key="message-sleep",
        ),
        timezone="Asia/Shanghai",
    )
    assert duplicate.created is False
    assert scalar(path, "SELECT COUNT(*) FROM state_facts") == 1
    assert scalar(path, "SELECT COUNT(*) FROM state_audits") == 1

    awake_time = datetime(2026, 12, 22, 0, 10, tzinfo=UTC)
    clock.current = awake_time
    awake_observation = extractor.extract(
        "我醒了",
        subject_id=subject_id,
        observation_id="obs-awake",
        idempotency_key="message-awake",
        observed_at=awake_time,
    )
    assert awake_observation is not None
    await engine.observe(
        subject_id,
        awake_observation,
        timezone="Asia/Shanghai",
    )

    active = await repository.list_active_facts(subject_id, DOMAIN)
    assert len(active) == 1
    awake_fact = active[0]
    assert awake_fact.id == "fact:obs-awake"
    assert awake_fact.value == "awake"
    assert awake_fact.supersedes_fact_id == "fact:obs-sleep"
    assert awake_fact.valid_to == datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    assert (
        scalar(
            path,
            "SELECT status FROM state_facts WHERE id = 'fact:obs-sleep'",
        )
        == "superseded"
    )

    audits = rows(
        path,
        "SELECT action, object_id, before_json, after_json FROM state_audits "
        "ORDER BY rowid",
    )
    assert [row["action"] for row in audits] == [
        "created",
        "created",
        "superseded",
    ]
    assert [row["object_id"] for row in audits] == [
        "fact:obs-sleep",
        "fact:obs-awake",
        "fact:obs-sleep",
    ]
    assert audits[1]["after_json"] is not None
    assert audits[2]["before_json"] is not None
    assert audits[2]["after_json"] is not None

    projection = await engine.resolve(
        subject_id,
        DOMAIN,
        awake_time + timedelta(minutes=1),
        timezone="Asia/Shanghai",
    )
    assert projection.state == "awake"
    assert projection.attributes == {"sleep": "awake"}
    assert projection.basis == "explicit_fact"
    assert projection.evidence_ids == ("fact:obs-awake",)

    snapshot = await engine.get_context(
        subject_id,
        domains=[DOMAIN],
        at=awake_time + timedelta(minutes=1),
        timezone="Asia/Shanghai",
    )
    assert list(snapshot.projections) == [DOMAIN]
    assert snapshot.projections[DOMAIN].state == "awake"
    assert snapshot.timezone == "Asia/Shanghai"
    assert snapshot.schema_version == 2
    serialized = snapshot.to_dict()
    assert serialized["projections"][DOMAIN]["state"] == "awake"
    json.dumps(serialized)

    empty_snapshot = await engine.get_context(
        subject_id,
        domains=[],
        at=awake_time,
        timezone="Asia/Shanghai",
    )
    assert dict(empty_snapshot.projections) == {}
    await engine.close()


@pytest.mark.asyncio
async def test_expired_sleep_fact_returns_unknown_without_inferring_awake(tmp_path):
    path = tmp_path / "state.sqlite3"
    start = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
    clock = MutableClock(start)
    engine, _ = make_engine(path, clock)
    await engine.initialize()
    observation = TemporalExtractor().extract(
        "我睡了",
        subject_id="platform:user-1",
        observation_id="obs-sleep",
        observed_at=start,
        idempotency_key="message-sleep",
    )
    assert observation is not None
    await engine.observe("platform:user-1", observation, timezone="UTC")

    still_valid = await engine.resolve(
        "platform:user-1",
        DOMAIN,
        start + timedelta(hours=11, minutes=59, seconds=59),
    )
    expired = await engine.resolve(
        "platform:user-1",
        DOMAIN,
        start + timedelta(hours=12),
    )

    assert still_valid.state == "sleeping"
    assert expired.state == "unknown"
    assert expired.attributes == {}
    assert expired.evidence_ids == ()
    assert (
        expired.uncertainty == "No currently valid explicit or confirmed Temporal state"
    )
    assert scalar(path, "SELECT COUNT(*) FROM state_facts") == 1
    assert (
        scalar(path, "SELECT status FROM state_facts WHERE id = 'fact:obs-sleep'")
        == "active"
    )
    await engine.close()


@pytest.mark.asyncio
async def test_work_end_supersedes_work_without_inferring_off(tmp_path):
    path = tmp_path / "state.sqlite3"
    work_start = datetime(2026, 12, 21, 1, 0, tzinfo=UTC)
    clock = MutableClock(work_start)
    engine, repository = make_engine(path, clock)
    await engine.initialize()
    extractor = TemporalExtractor()
    subject_id = "platform:user-1"

    start_observation = extractor.extract(
        "我上班了",
        subject_id=subject_id,
        observation_id="obs-work-start",
        observed_at=work_start,
    )
    assert start_observation is not None
    await engine.observe(
        subject_id,
        start_observation,
        timezone="Asia/Shanghai",
    )
    working = await engine.resolve(
        subject_id,
        DOMAIN,
        work_start + timedelta(hours=1),
        timezone="Asia/Shanghai",
    )
    assert working.state == "working"
    assert working.valid_until == datetime(2026, 12, 21, 16, 0, tzinfo=UTC)

    work_end = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
    clock.current = work_end
    end_observation = extractor.extract(
        "我下班了",
        subject_id=subject_id,
        observation_id="obs-work-end",
        observed_at=work_end,
    )
    assert end_observation is not None
    end_result = await engine.observe(
        subject_id,
        end_observation,
        timezone="Asia/Shanghai",
    )
    assert end_result.observation.processing_status == "processed"
    assert await repository.list_active_facts(subject_id, DOMAIN) == []
    assert scalar(path, "SELECT COUNT(*) FROM state_facts") == 1
    assert (
        scalar(
            path,
            "SELECT status FROM state_facts WHERE id = 'fact:obs-work-start'",
        )
        == "superseded"
    )

    projection = await engine.resolve(
        subject_id,
        DOMAIN,
        work_end + timedelta(minutes=1),
        timezone="Asia/Shanghai",
    )
    assert projection.state == "unknown"
    assert projection.attributes == {}
    await engine.close()


class RaisingProcessor:
    domain = DOMAIN

    def process(
        self,
        observation,
        active_facts,
        *,
        active_exceptions=None,
        at,
        timezone,
    ):
        raise RuntimeError("domain processing failed")


@pytest.mark.asyncio
async def test_processing_failure_leaves_observation_pending(tmp_path):
    path = tmp_path / "state.sqlite3"
    repository = SqliteObservationRepository(path)
    engine = ContextStateEngine(
        repository,
        MutableClock(datetime(2026, 12, 21, tzinfo=UTC)),
        processors={DOMAIN: RaisingProcessor()},
        resolvers={DOMAIN: TemporalResolver()},
    )
    await engine.initialize()
    observation = Observation(
        id="obs-failing",
        subject_id="platform:user-1",
        domain=DOMAIN,
        observation_type=SLEEP_STARTED,
        payload={"event": SLEEP_STARTED},
        source_kind="user_expression",
        observed_at=datetime(2026, 12, 21, tzinfo=UTC),
        idempotency_key="message-failing",
    )

    with pytest.raises(RuntimeError, match="domain processing failed"):
        await engine.observe(observation.subject_id, observation)

    status = scalar(
        path,
        "SELECT processing_status FROM observations WHERE id = 'obs-failing'",
    )
    assert status == "pending"
    assert scalar(path, "SELECT COUNT(*) FROM state_facts") == 0
    assert scalar(path, "SELECT COUNT(*) FROM state_audits") == 0
    await engine.close()


def make_fact(
    *,
    fact_id: str,
    observation_id: str,
    value: str,
    created_at: datetime,
) -> StateFact:
    return StateFact(
        id=fact_id,
        subject_id="platform:user-1",
        domain=DOMAIN,
        key="sleep",
        value=value,
        source_observation_id=observation_id,
        source_type="user_expression",
        confidence=None,
        valid_from=created_at,
        valid_to=created_at + timedelta(hours=12),
        created_at=created_at,
        status="active",
        created_by="user",
    )


def make_audit(
    *,
    audit_id: str,
    observation_id: str,
    fact: StateFact,
    action: str,
    created_at: datetime,
) -> StateAudit:
    return StateAudit(
        id=audit_id,
        subject_id=fact.subject_id,
        domain=DOMAIN,
        object_type="state_fact",
        object_id=fact.id,
        action=action,
        before=None,
        after=fact.to_dict(),
        reason="test",
        source_observation_id=observation_id,
        actor="user",
        occurred_at=created_at,
        effective_at=fact.valid_from,
    )


@pytest.mark.asyncio
async def test_fact_and_audit_transaction_rolls_back_on_failure(tmp_path):
    path = tmp_path / "state.sqlite3"
    repository = SqliteObservationRepository(path)
    await repository.initialize()
    created_at = datetime(2026, 12, 21, tzinfo=UTC)
    observation_one = Observation(
        id="obs-1",
        subject_id="platform:user-1",
        domain=DOMAIN,
        observation_type=SLEEP_STARTED,
        payload={},
        source_kind="user_expression",
        observed_at=created_at,
        idempotency_key="message-1",
    )
    observation_two = Observation(
        id="obs-2",
        subject_id="platform:user-1",
        domain=DOMAIN,
        observation_type=AWAKE,
        payload={},
        source_kind="user_expression",
        observed_at=created_at + timedelta(hours=1),
        idempotency_key="message-2",
    )
    await repository.save(observation_one)
    fact_one = make_fact(
        fact_id="fact:obs-1",
        observation_id="obs-1",
        value="sleeping",
        created_at=created_at,
    )
    await repository.apply_processing(
        "obs-1",
        ProcessingDecision(
            new_fact=fact_one,
            audit_entries=(
                make_audit(
                    audit_id="audit:1",
                    observation_id="obs-1",
                    fact=fact_one,
                    action="created",
                    created_at=created_at,
                ),
            ),
        ),
    )
    await repository.save(observation_two)

    bad_fact = StateFact(
        id="fact:obs-1",
        subject_id="platform:user-1",
        domain=DOMAIN,
        key="sleep",
        value="awake",
        source_observation_id="obs-2",
        source_type="user_expression",
        confidence=None,
        valid_from=created_at + timedelta(hours=1),
        valid_to=created_at + timedelta(hours=13),
        created_at=created_at + timedelta(hours=1),
        status="active",
        created_by="user",
        supersedes_fact_id=fact_one.id,
    )
    with pytest.raises(PersistenceError):
        await repository.apply_processing(
            "obs-2",
            ProcessingDecision(
                new_fact=bad_fact,
                superseded_fact_ids=(fact_one.id,),
                audit_entries=(
                    make_audit(
                        audit_id="audit:2",
                        observation_id="obs-2",
                        fact=bad_fact,
                        action="created",
                        created_at=created_at + timedelta(hours=1),
                    ),
                    make_audit(
                        audit_id="audit:3",
                        observation_id="obs-2",
                        fact=fact_one,
                        action="superseded",
                        created_at=created_at + timedelta(hours=1),
                    ),
                ),
            ),
        )

    assert (
        scalar(
            path,
            "SELECT status FROM state_facts WHERE id = 'fact:obs-1'",
        )
        == "active"
    )
    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations WHERE id = 'obs-2'",
        )
        == "pending"
    )
    assert scalar(path, "SELECT COUNT(*) FROM state_facts") == 1
    assert scalar(path, "SELECT COUNT(*) FROM state_audits") == 1
    await repository.close()
