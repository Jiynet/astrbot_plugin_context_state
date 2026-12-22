from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from data.plugins.astrbot_plugin_context_state.core import (
    ContextStateEngine,
    PersistenceError,
    ProcessingDecision,
    StateAudit,
    StateCorrection,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal import (
    TemporalCorrector,
    TemporalDomainProcessor,
    TemporalExtractor,
    TemporalResolver,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal.models import (
    BASELINE_CANDIDATE_REQUESTED,
    DOMAIN,
    EXCEPTION_CREATED,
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
        correctors={DOMAIN: TemporalCorrector()},
    )
    return engine, repository


def scalar(path: Path, sql: str) -> object:
    with sqlite3.connect(path) as connection:
        row = connection.execute(sql).fetchone()
    return row[0] if row else None


def extract(
    text: str,
    *,
    observation_id: str,
    subject_id: str = "platform:user-1",
    observed_at: datetime | None = None,
):
    return TemporalExtractor().extract(
        text,
        subject_id=subject_id,
        observation_id=observation_id,
        observed_at=observed_at,
        idempotency_key=f"message:{observation_id}",
    )


def test_extractor_supports_exceptions_and_baseline_candidates():
    holiday = extract("今天请假", observation_id="holiday")
    overtime = extract("今晚加班", observation_id="overtime")
    baseline = extract("以后改成 9 点上班", observation_id="baseline")
    night = extract("以后夜班 22 点到次日 6 点", observation_id="night")

    assert holiday is not None
    assert holiday.observation_type == EXCEPTION_CREATED
    assert holiday.payload == {
        "exception": {
            "key": "availability",
            "value": "off",
            "kind": "local_day",
        }
    }
    assert overtime is not None
    assert overtime.payload["exception"] == {
        "key": "work",
        "value": "working",
        "kind": "evening",
    }
    assert baseline is not None
    assert baseline.observation_type == BASELINE_CANDIDATE_REQUESTED
    assert baseline.payload["baseline"] == {
        "weekdays": [0, 1, 2, 3, 4],
        "start": "09:00",
        "end": "18:00",
    }
    assert night is not None
    assert night.payload["baseline"] == {
        "weekdays": [0, 1, 2, 3, 4],
        "start": "22:00",
        "end": "06:00",
    }
    assert extract("以后可能改", observation_id="ambiguous") is None


@pytest.mark.asyncio
async def test_baseline_candidate_requires_confirmation_and_versions(tmp_path):
    path = tmp_path / "state.sqlite3"
    clock = MutableClock(datetime(2026, 12, 21, 1, 0, tzinfo=UTC))
    engine, repository = make_engine(path, clock)
    await engine.initialize()
    subject = "platform:user-1"

    first_obs = extract("以后改成 9 点上班", observation_id="baseline-1")
    assert first_obs is not None
    await engine.observe(subject, first_obs, timezone="Asia/Shanghai")

    assert await repository.list_active_baselines(subject, DOMAIN) == []
    before_confirm = await engine.resolve(
        subject,
        DOMAIN,
        datetime(2026, 12, 21, 2, 0, tzinfo=UTC),
        timezone="Asia/Shanghai",
    )
    assert before_confirm.state == "unknown"
    pending = await engine.get_pending_baseline_candidate(subject)
    assert pending is not None
    assert pending.status == "pending"

    first_baseline = await engine.confirm_baseline(subject)
    assert first_baseline.version == 1
    assert first_baseline.value["start"] == "09:00"
    assert first_baseline.value["end"] == "18:00"
    inferred = await engine.resolve(
        subject,
        DOMAIN,
        datetime(2026, 12, 21, 2, 0, tzinfo=UTC),
        timezone="Asia/Shanghai",
    )
    assert inferred.state == "scheduled_work"
    assert inferred.attributes == {"work": "scheduled"}
    assert inferred.basis == "baseline"
    assert inferred.claims[0].assertion_kind == "expected"
    assert inferred.claims[0].expiration_basis == "baseline_schedule"
    assert inferred.uncertainty is not None
    assert "actual activity is not confirmed" in inferred.uncertainty

    clock.current = datetime(2026, 12, 21, 1, 10, tzinfo=UTC)
    rejected_obs = extract("以后改成 10 点上班", observation_id="baseline-2")
    assert rejected_obs is not None
    await engine.observe(subject, rejected_obs, timezone="Asia/Shanghai")
    rejected = await engine.reject_baseline(subject)
    assert rejected.status == "rejected"
    active = await repository.list_active_baselines(subject, DOMAIN)
    assert len(active) == 1
    assert active[0].version == 1

    clock.current = datetime(2026, 12, 21, 1, 20, tzinfo=UTC)
    second_obs = extract(
        "以后改成 10 点到 19 点上班",
        observation_id="baseline-3",
    )
    assert second_obs is not None
    await engine.observe(subject, second_obs, timezone="Asia/Shanghai")
    second_baseline = await engine.confirm_baseline(subject)
    assert second_baseline.version == 2
    assert second_baseline.value["start"] == "10:00"
    assert second_baseline.value["end"] == "19:00"
    assert second_baseline.supersedes_baseline_id == first_baseline.id
    assert (
        scalar(
            path,
            f"SELECT status FROM state_baselines WHERE id = '{first_baseline.id}'",
        )
        == "superseded"
    )
    active = await repository.list_active_baselines(subject, DOMAIN)
    assert [baseline.version for baseline in active] == [2]

    before_new_start = await engine.resolve(
        subject,
        DOMAIN,
        datetime(2026, 12, 21, 1, 30, tzinfo=UTC),
        timezone="Asia/Shanghai",
    )
    after_new_start = await engine.resolve(
        subject,
        DOMAIN,
        datetime(2026, 12, 21, 2, 30, tzinfo=UTC),
        timezone="Asia/Shanghai",
    )
    assert before_new_start.state == "unknown"
    assert after_new_start.state == "scheduled_work"

    deviation = extract(
        "我醒了",
        observation_id="single-deviation",
        observed_at=clock.current,
    )
    assert deviation is not None
    await engine.observe(subject, deviation, timezone="Asia/Shanghai")
    unchanged_baselines = await repository.list_active_baselines(subject, DOMAIN)
    assert len(unchanged_baselines) == 1
    assert unchanged_baselines[0].version == 2

    history = await engine.get_history(subject, DOMAIN, limit=20)
    object_actions = {(audit.object_type, audit.action) for audit in history}
    assert ("baseline_candidate", "created") in object_actions
    assert ("baseline_candidate", "confirmed") in object_actions
    assert ("baseline_candidate", "rejected") in object_actions
    assert ("state_baseline", "created") in object_actions
    assert ("state_baseline", "superseded") in object_actions
    await engine.close()


@pytest.mark.asyncio
async def test_exception_overrides_baseline_until_local_day_expiry(tmp_path):
    path = tmp_path / "state.sqlite3"
    clock = MutableClock(datetime(2026, 12, 21, 1, 0, tzinfo=UTC))
    engine, repository = make_engine(path, clock)
    await engine.initialize()
    subject = "platform:user-1"

    baseline_obs = extract("以后改成 9 点上班", observation_id="baseline")
    assert baseline_obs is not None
    await engine.observe(subject, baseline_obs, timezone="Asia/Shanghai")
    await engine.confirm_baseline(subject)

    clock.current = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
    exception_obs = extract("今天请假", observation_id="leave")
    assert exception_obs is not None
    await engine.observe(subject, exception_obs, timezone="Asia/Shanghai")
    active_exceptions = await repository.list_active_exceptions(subject, DOMAIN)
    assert len(active_exceptions) == 1
    assert active_exceptions[0].key == "availability"
    assert active_exceptions[0].value == "off"

    on_leave = await engine.resolve(
        subject,
        DOMAIN,
        datetime(2026, 12, 21, 2, 30, tzinfo=UTC),
        timezone="Asia/Shanghai",
    )
    assert on_leave.state == "off"
    assert on_leave.basis == "exception"
    assert on_leave.attributes == {"availability": "off"}
    assert on_leave.claims[0].assertion_kind == "observed"
    assert on_leave.claims[0].expiration_basis == "explicit"

    next_day = await engine.resolve(
        subject,
        DOMAIN,
        datetime(2026, 12, 22, 2, 0, tzinfo=UTC),
        timezone="Asia/Shanghai",
    )
    assert next_day.state == "scheduled_work"
    assert next_day.basis == "baseline"
    assert next_day.attributes == {"work": "scheduled"}
    await engine.close()


@pytest.mark.asyncio
async def test_correction_replaces_and_revokes_with_history(tmp_path):
    path = tmp_path / "state.sqlite3"
    clock = MutableClock(datetime(2026, 12, 21, 15, 30, tzinfo=UTC))
    engine, repository = make_engine(path, clock)
    await engine.initialize()
    subject = "platform:user-1"

    sleep_obs = extract("我睡了", observation_id="sleep", observed_at=clock.current)
    assert sleep_obs is not None
    await engine.observe(subject, sleep_obs, timezone="Asia/Shanghai")
    correction = StateCorrection(
        id="correction-1",
        subject_id=subject,
        domain=DOMAIN,
        action="set_state",
        state="清醒",
        reason="User command /状态 修正 清醒",
    )
    await engine.correct(subject, correction, timezone="Asia/Shanghai")

    projection = await engine.resolve(
        subject,
        DOMAIN,
        clock.current,
        timezone="Asia/Shanghai",
    )
    assert projection.state == "awake"
    assert projection.basis == "correction"
    facts = await repository.list_active_facts(subject, DOMAIN)
    assert len(facts) == 1
    assert facts[0].source_type == "user_correction"
    assert (
        scalar(path, "SELECT status FROM state_facts WHERE id = 'fact:sleep'")
        == "superseded"
    )

    revoke = StateCorrection(
        id="correction-2",
        subject_id=subject,
        domain=DOMAIN,
        action="revoke_all",
        state=None,
        reason="User command /状态 修正 撤销",
    )
    await engine.correct(subject, revoke, timezone="Asia/Shanghai")
    assert await repository.list_active_facts(subject, DOMAIN) == []
    revoked_projection = await engine.resolve(
        subject,
        DOMAIN,
        clock.current,
        timezone="Asia/Shanghai",
    )
    assert revoked_projection.state == "unknown"
    assert (
        scalar(
            path,
            "SELECT status FROM state_facts WHERE id = 'fact:correction-1'",
        )
        == "revoked"
    )

    history = await engine.get_history(subject, DOMAIN, limit=20)
    actions = [audit.action for audit in history]
    assert "corrected" in actions
    assert "revoked" in actions
    await engine.close()


@pytest.mark.asyncio
async def test_saved_subject_timezone_overrides_session_timezone(tmp_path):
    path = tmp_path / "state.sqlite3"
    event_time = datetime(2026, 12, 21, 15, 30, tzinfo=UTC)
    clock = MutableClock(event_time)
    engine, _ = make_engine(path, clock)
    await engine.initialize()
    subject = "platform:user-1"

    await engine.set_subject_timezone(subject, "Asia/Tokyo")
    assert await engine.get_subject_timezone(subject) == "Asia/Tokyo"
    exception = extract(
        "今天请假",
        observation_id="tokyo-leave",
        observed_at=event_time,
    )
    assert exception is not None
    await engine.observe(subject, exception, timezone="UTC")

    projection = await engine.resolve(
        subject,
        DOMAIN,
        datetime(2026, 12, 21, 16, 0, tzinfo=UTC),
        timezone="UTC",
    )
    assert projection.state == "off"
    assert projection.basis == "exception"
    await engine.close()


@pytest.mark.asyncio
async def test_correction_transaction_rolls_back_on_fact_failure(tmp_path):
    path = tmp_path / "state.sqlite3"
    clock = MutableClock(datetime(2026, 12, 21, 15, 30, tzinfo=UTC))
    engine, repository = make_engine(path, clock)
    await engine.initialize()
    subject = "platform:user-1"
    observation = extract("我睡了", observation_id="sleep", observed_at=clock.current)
    assert observation is not None
    await engine.observe(subject, observation, timezone="UTC")
    old_fact = (await repository.list_active_facts(subject, DOMAIN))[0]
    audit_count = scalar(path, "SELECT COUNT(*) FROM state_audits")

    duplicate_fact = replace(
        old_fact,
        value="awake",
        source_observation_id=None,
        source_type="user_correction",
        created_by="user_correction",
        supersedes_fact_id=None,
    )
    decision = ProcessingDecision(
        new_fact=duplicate_fact,
        revoked_fact_ids=(old_fact.id,),
        audit_entries=(
            StateAudit(
                id="audit:bad-new",
                subject_id=subject,
                domain=DOMAIN,
                object_type="state_fact",
                object_id=duplicate_fact.id,
                action="corrected",
                before=None,
                after=duplicate_fact.to_dict(),
                reason="bad correction",
                source_observation_id=None,
                actor="user",
                occurred_at=clock.current,
                effective_at=clock.current,
            ),
            StateAudit(
                id="audit:bad-revoke",
                subject_id=subject,
                domain=DOMAIN,
                object_type="state_fact",
                object_id=old_fact.id,
                action="revoked",
                before=old_fact.to_dict(),
                after=replace(old_fact, status="revoked").to_dict(),
                reason="bad correction",
                source_observation_id=None,
                actor="user",
                occurred_at=clock.current,
                effective_at=clock.current,
            ),
        ),
    )

    with pytest.raises(PersistenceError):
        await repository.apply_correction(subject, DOMAIN, decision)

    assert (await repository.list_active_facts(subject, DOMAIN))[0].id == old_fact.id
    assert scalar(path, "SELECT COUNT(*) FROM state_audits") == audit_count
    await engine.close()


@pytest.mark.asyncio
async def test_observed_retraction_supersedes_matching_exception_without_opposite_fact(
    tmp_path,
):
    path = tmp_path / "state.sqlite3"
    clock = MutableClock(datetime(2026, 12, 21, 2, 0, tzinfo=UTC))
    engine, repository = make_engine(path, clock)
    await engine.initialize()
    subject = "platform:user-1"

    leave = extract("今天请假", observation_id="leave")
    assert leave is not None
    await engine.observe(subject, leave, timezone="Asia/Shanghai")
    assert len(await repository.list_active_exceptions(subject, DOMAIN)) == 1

    correction = extract(
        "我之前说今天请假，其实没有",
        observation_id="retract-leave",
    )
    assert correction is not None
    result = await engine.observe(
        subject,
        correction,
        timezone="Asia/Shanghai",
    )

    assert result.observation.processing_status == "processed"
    assert await repository.list_active_exceptions(subject, DOMAIN) == []
    assert await repository.list_active_facts(subject, DOMAIN) == []
    assert (
        scalar(
            path,
            "SELECT status FROM state_exceptions WHERE id = 'exception:leave'",
        )
        == "superseded"
    )
    assert (
        scalar(
            path,
            "SELECT COUNT(*) FROM state_audits "
            "WHERE action = 'corrected' AND object_type = 'state_exception'",
        )
        == 1
    )
    await engine.close()


@pytest.mark.asyncio
async def test_evening_overtime_can_be_retracted_before_its_start(tmp_path):
    path = tmp_path / "state.sqlite3"
    clock = MutableClock(datetime(2026, 12, 21, 2, 0, tzinfo=UTC))
    engine, repository = make_engine(path, clock)
    await engine.initialize()
    subject = "platform:user-1"

    overtime = extract("今晚加班", observation_id="overtime")
    assert overtime is not None
    await engine.observe(subject, overtime, timezone="Asia/Shanghai")
    assert len(await repository.list_active_exceptions(subject, DOMAIN)) == 1

    correction = extract("我今晚不加班了", observation_id="retract-overtime")
    assert correction is not None
    await engine.observe(subject, correction, timezone="Asia/Shanghai")

    assert await repository.list_active_exceptions(subject, DOMAIN) == []
    assert await repository.list_active_facts(subject, DOMAIN) == []
    await engine.close()
