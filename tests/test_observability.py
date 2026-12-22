from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from data.plugins.astrbot_plugin_context_state.adapters.astrbot.telemetry import (
    AstrBotTelemetry,
)
from data.plugins.astrbot_plugin_context_state.core import (
    ContextStateEngine,
    ObservationValidationError,
    StateCorrection,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal import (
    TemporalCorrector,
    TemporalDomainProcessor,
    TemporalExtractor,
    TemporalResolver,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal.models import DOMAIN
from data.plugins.astrbot_plugin_context_state.infrastructure.sqlite import (
    SqliteObservationRepository,
)


class MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


class RecordingTelemetry:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def record(
        self,
        event: str,
        *,
        subject_id: str | None = None,
        domain: str | None = None,
        reason_code: str | None = None,
        duration_ms: float | None = None,
        schema_version: int | None = None,
    ) -> None:
        self.events.append(
            (
                event,
                {
                    "subject_id": subject_id,
                    "domain": domain,
                    "reason_code": reason_code,
                    "duration_ms": duration_ms,
                    "schema_version": schema_version,
                },
            )
        )

    @property
    def names(self) -> list[str]:
        return [event for event, _ in self.events]


@pytest.mark.asyncio
async def test_engine_records_minimal_lifecycle_events(tmp_path):
    now = datetime(2026, 12, 21, 1, 0, tzinfo=UTC)
    clock = MutableClock(now)
    telemetry = RecordingTelemetry()
    repository = SqliteObservationRepository(tmp_path / "state.sqlite3")
    engine = ContextStateEngine(
        repository,
        clock,
        processors={DOMAIN: TemporalDomainProcessor()},
        resolvers={DOMAIN: TemporalResolver()},
        correctors={DOMAIN: TemporalCorrector()},
        telemetry=telemetry,
    )
    await engine.initialize()
    subject = "platform:user-1"
    extractor = TemporalExtractor()

    sleep = extractor.extract(
        "我睡了",
        subject_id=subject,
        observation_id="sleep",
        observed_at=now,
        idempotency_key="message-sleep",
    )
    assert sleep is not None
    await engine.observe(subject, sleep, timezone="Asia/Shanghai")
    await engine.observe(subject, sleep, timezone="Asia/Shanghai")
    await engine.resolve(subject, DOMAIN, now, timezone="Asia/Shanghai")
    await engine.resolve(
        subject,
        DOMAIN,
        now + timedelta(hours=12),
        timezone="Asia/Shanghai",
    )
    awake = extractor.extract(
        "我醒了",
        subject_id=subject,
        observation_id="awake",
        observed_at=now,
        idempotency_key="message-awake",
    )
    assert awake is not None
    await engine.observe(subject, awake, timezone="Asia/Shanghai")

    proposal = extractor.extract(
        "以后改成 9 点上班",
        subject_id=subject,
        observation_id="baseline-1",
        observed_at=now,
        idempotency_key="message-baseline-1",
    )
    assert proposal is not None
    await engine.observe(subject, proposal, timezone="Asia/Shanghai")
    await engine.confirm_baseline(subject)
    rejected_proposal = extractor.extract(
        "以后改成 10 点上班",
        subject_id=subject,
        observation_id="baseline-2",
        observed_at=now,
        idempotency_key="message-baseline-2",
    )
    assert rejected_proposal is not None
    await engine.observe(subject, rejected_proposal, timezone="Asia/Shanghai")
    await engine.reject_baseline(subject)
    await engine.correct(
        subject,
        StateCorrection(
            id="revoke",
            subject_id=subject,
            domain=DOMAIN,
            action="revoke_all",
            state=None,
            reason="test correction",
        ),
        timezone="Asia/Shanghai",
    )
    with pytest.raises(ObservationValidationError):
        await engine.observe(
            subject,
            replace(sleep, subject_id="other:user"),
            timezone="Asia/Shanghai",
        )

    assert "observation.accepted" in telemetry.names
    assert "observation.duplicate" in telemetry.names
    assert "observation.rejected" in telemetry.names
    assert "fact.created" in telemetry.names
    assert "fact.superseded" in telemetry.names
    assert "fact.revoked" in telemetry.names
    assert "baseline.candidate" in telemetry.names
    assert "baseline.confirmed" in telemetry.names
    assert "baseline.rejected" in telemetry.names
    assert "projection.resolved" in telemetry.names
    assert "projection.unknown" in telemetry.names
    assert "correction.applied" in telemetry.names
    assert all(
        fields["schema_version"] == 1
        for _, fields in telemetry.events
        if fields["schema_version"] is not None
    )
    await engine.close()


def test_astrbot_telemetry_counts_and_redacts_subject_id():
    class FakeLogger:
        def __init__(self) -> None:
            self.records: list[logging.LogRecord] = []

        def debug(self, message, *args) -> None:
            self.records.append(
                logging.LogRecord(
                    "test",
                    logging.DEBUG,
                    __file__,
                    1,
                    message,
                    args,
                    None,
                )
            )

    logger = FakeLogger()
    telemetry = AstrBotTelemetry(logger)
    subject_id = "lark-primary:secret-user-id"
    telemetry.record(
        "observation.accepted",
        subject_id=subject_id,
        domain="temporal",
        reason_code="processed",
        duration_ms=1.234,
        schema_version=1,
    )

    assert telemetry.counters["observation.accepted"] == 1
    text = logger.records[0].getMessage()
    assert subject_id not in text
    assert "subject_ref=" in text
    assert "domain=temporal" in text
    assert "reason_code=processed" in text
    assert "duration_ms=1.23" in text
    assert "schema_version=1" in text
