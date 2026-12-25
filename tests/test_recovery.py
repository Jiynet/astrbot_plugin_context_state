from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from data.plugins.astrbot_plugin_context_state.adapters.astrbot import (
    context_provider as context_provider_module,
)
from data.plugins.astrbot_plugin_context_state.adapters.astrbot import (
    service as service_module,
)
from data.plugins.astrbot_plugin_context_state.adapters.astrbot.context_provider import (
    AstrBotContextProvider,
)
from data.plugins.astrbot_plugin_context_state.adapters.astrbot.service import (
    AstrBotContextStateService,
)
from data.plugins.astrbot_plugin_context_state.core import (
    ContextStateEngine,
    Observation,
    ProcessingDecision,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal import (
    TemporalDomainProcessor,
    TemporalExtractor,
    TemporalResolver,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal.models import (
    DOMAIN,
    SLEEP_STARTED,
)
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
        self.events: list[tuple[str, str | None]] = []
        self.durations: list[tuple[str, float | None]] = []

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
        self.events.append((event, reason_code))
        self.durations.append((event, duration_ms))


class SelectiveFailureProcessor:
    domain = DOMAIN

    def __init__(self, fail_observation_id: str | None) -> None:
        self.fail_observation_id = fail_observation_id
        self._delegate = TemporalDomainProcessor()

    def process(
        self,
        observation: Observation,
        active_facts,
        *,
        active_exceptions=None,
        at: datetime,
        timezone: str,
    ):
        if observation.id == self.fail_observation_id:
            raise RuntimeError("simulated processing failure")
        return self._delegate.process(
            observation,
            active_facts,
            active_exceptions=active_exceptions,
            at=at,
            timezone=timezone,
        )


def make_engine(
    path: Path,
    clock: MutableClock,
    *,
    processor=None,
    telemetry=None,
) -> ContextStateEngine:
    return ContextStateEngine(
        SqliteObservationRepository(path),
        clock,
        processors={DOMAIN: processor or TemporalDomainProcessor()},
        resolvers={DOMAIN: TemporalResolver()},
        telemetry=telemetry,
    )


def pending_observation(
    text: str,
    *,
    observation_id: str,
    subject_id: str,
    observed_at: datetime,
) -> Observation:
    observation = TemporalExtractor().extract(
        text,
        subject_id=subject_id,
        observation_id=observation_id,
        observed_at=observed_at,
        idempotency_key=observation_id,
    )
    assert observation is not None
    return observation


def scalar(path: Path, sql: str) -> object:
    with sqlite3.connect(path) as connection:
        row = connection.execute(sql).fetchone()
    return row[0] if row else None


@pytest.mark.asyncio
async def test_startup_recovers_pending_after_watermark_in_order(tmp_path):
    path = tmp_path / "state.sqlite3"
    subject = "platform:user-1"
    clock = MutableClock(datetime(2026, 12, 21, 15, 0, tzinfo=UTC))
    repository = SqliteObservationRepository(path)
    await repository.initialize()
    await repository.set_subject_timezone(subject, "Asia/Shanghai")

    processed = Observation(
        id="processed-watermark",
        subject_id=subject,
        domain=DOMAIN,
        observation_type=SLEEP_STARTED,
        payload={"event": SLEEP_STARTED},
        source_kind="user_expression",
        observed_at=datetime(2026, 12, 21, 15, 0, tzinfo=UTC),
        idempotency_key="processed-watermark",
    )
    await repository.save(processed)
    await repository.apply_processing(processed.id, ProcessingDecision())
    await repository.save(
        pending_observation(
            "我睡了",
            observation_id="pending-sleep",
            subject_id=subject,
            observed_at=datetime(2026, 12, 21, 15, 30, tzinfo=UTC),
        )
    )
    await repository.save(
        pending_observation(
            "我醒了",
            observation_id="pending-awake",
            subject_id=subject,
            observed_at=datetime(2026, 12, 22, 0, 10, tzinfo=UTC),
        )
    )
    await repository.close()

    clock.current = datetime(2026, 12, 22, 0, 11, tzinfo=UTC)
    engine = make_engine(path, clock)
    await engine.initialize()

    projection = await engine.resolve(
        subject,
        DOMAIN,
        clock.current,
        timezone="Asia/Shanghai",
    )
    assert projection.state == "awake"
    await engine.close()

    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations WHERE id = 'pending-sleep'",
        )
        == "processed"
    )
    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations WHERE id = 'pending-awake'",
        )
        == "processed"
    )
    assert scalar(path, "SELECT COUNT(*) FROM state_facts") == 2
    assert scalar(path, "SELECT COUNT(*) FROM state_audits") == 3

    restarted = make_engine(path, clock)
    await restarted.initialize()
    await restarted.close()
    assert scalar(path, "SELECT COUNT(*) FROM state_facts") == 2
    assert scalar(path, "SELECT COUNT(*) FROM state_audits") == 3


@pytest.mark.asyncio
async def test_stale_pending_is_rejected_and_watermark_is_subject_scoped(tmp_path):
    path = tmp_path / "state.sqlite3"
    subject_a = "platform:user-a"
    subject_b = "platform:user-b"
    clock = MutableClock(datetime(2026, 12, 22, 1, 0, tzinfo=UTC))
    repository = SqliteObservationRepository(path)
    await repository.initialize()

    await repository.save(
        pending_observation(
            "我睡了",
            observation_id="a-stale",
            subject_id=subject_a,
            observed_at=datetime(2026, 12, 22, 0, 1, tzinfo=UTC),
        )
    )
    processed = Observation(
        id="a-watermark",
        subject_id=subject_a,
        domain=DOMAIN,
        observation_type=SLEEP_STARTED,
        payload={"event": SLEEP_STARTED},
        source_kind="user_expression",
        observed_at=datetime(2026, 12, 22, 0, 2, tzinfo=UTC),
        idempotency_key="a-watermark",
    )
    await repository.save(processed)
    await repository.apply_processing(processed.id, ProcessingDecision())
    await repository.save(
        pending_observation(
            "我醒了",
            observation_id="a-newer",
            subject_id=subject_a,
            observed_at=datetime(2026, 12, 22, 0, 3, tzinfo=UTC),
        )
    )
    await repository.save(
        pending_observation(
            "我睡了",
            observation_id="b-older-than-a-watermark",
            subject_id=subject_b,
            observed_at=datetime(2026, 12, 22, 0, 1, tzinfo=UTC),
        )
    )
    await repository.close()

    engine = make_engine(path, clock)
    await engine.initialize()
    await engine.close()

    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations WHERE id = 'a-stale'",
        )
        == "rejected"
    )
    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations WHERE id = 'a-newer'",
        )
        == "processed"
    )
    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations "
            "WHERE id = 'b-older-than-a-watermark'",
        )
        == "processed"
    )
    assert scalar(path, "SELECT COUNT(*) FROM state_facts") == 2
    assert scalar(path, "SELECT COUNT(*) FROM state_audits") == 2


@pytest.mark.asyncio
async def test_recovery_failure_does_not_block_startup_or_other_subjects(tmp_path):
    path = tmp_path / "state.sqlite3"
    failing_subject = "platform:user-failing"
    healthy_subject = "platform:user-healthy"
    clock = MutableClock(datetime(2026, 12, 22, 1, 0, tzinfo=UTC))
    repository = SqliteObservationRepository(path)
    await repository.initialize()
    await repository.save(
        pending_observation(
            "我睡了",
            observation_id="recover-a-fail",
            subject_id=failing_subject,
            observed_at=datetime(2026, 12, 22, 0, 1, tzinfo=UTC),
        )
    )
    await repository.save(
        pending_observation(
            "我醒了",
            observation_id="recover-b-ok",
            subject_id=healthy_subject,
            observed_at=datetime(2026, 12, 22, 0, 2, tzinfo=UTC),
        )
    )
    await repository.close()

    telemetry = RecordingTelemetry()
    processor = SelectiveFailureProcessor("recover-a-fail")
    engine = make_engine(
        path,
        clock,
        processor=processor,
        telemetry=telemetry,
    )
    await engine.initialize()

    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations WHERE id = 'recover-a-fail'",
        )
        == "pending"
    )
    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations WHERE id = 'recover-b-ok'",
        )
        == "processed"
    )
    assert ("observation.recovery_failed", "RuntimeError") in telemetry.events
    assert ("observation.recovered", "processed") in telemetry.events

    processor.fail_observation_id = None
    await engine.initialize()
    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations WHERE id = 'recover-a-fail'",
        )
        == "pending"
    )

    normal_subject = "platform:user-normal"
    normal_observation = pending_observation(
        "我醒了",
        observation_id="normal-after-recovery-failure",
        subject_id=normal_subject,
        observed_at=clock.current,
    )
    result = await engine.observe(
        normal_subject,
        normal_observation,
        timezone="UTC",
    )
    assert result.observation.processing_status == "processed"
    await engine.close()

    restarted = make_engine(path, clock)
    await restarted.initialize()
    await restarted.close()
    assert (
        scalar(
            path,
            "SELECT processing_status FROM observations WHERE id = 'recover-a-fail'",
        )
        == "processed"
    )


class SlowProbeEngine:
    async def get_subject_timezone(self, subject_id: str) -> str | None:
        await asyncio.sleep(0.08)
        return None

    async def get_context(self, *args, **kwargs):
        await asyncio.sleep(0.08)
        return SimpleNamespace(to_dict=lambda: {})


@pytest.mark.asyncio
async def test_service_timeout_covers_timezone_lookup_and_snapshot_query(
    monkeypatch,
):
    monkeypatch.setattr(service_module, "_SERVICE_TIMEOUT_SECONDS", 0.12)
    context = MagicMock()
    context.get_config.return_value = {"timezone": "UTC"}
    service = AstrBotContextStateService(SlowProbeEngine(), context)

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await service.get_context("platform-1", "user-1")
    elapsed = time.monotonic() - started

    assert elapsed < 0.24


@pytest.mark.asyncio
async def test_context_provider_timeout_covers_timezone_lookup_and_snapshot_query(
    monkeypatch,
):
    monkeypatch.setattr(context_provider_module, "_ENGINE_TIMEOUT_SECONDS", 0.12)
    context = MagicMock()
    context.get_config.return_value = {
        "timezone": "UTC",
        "agent": {"runtime": "astrbot"},
    }
    event = MagicMock()
    event.event_kind = "message"
    event.is_private_chat.return_value = True
    event.get_platform_id.return_value = "platform-1"
    event.get_self_id.return_value = "bot-1"
    event.get_sender_id.return_value = "user-1"
    event.message_obj = SimpleNamespace(message_id="message-1")
    event.unified_msg_origin = "umo-1"
    event.message_str = "我现在是什么状态"
    event.get_extra.return_value = None
    request = SimpleNamespace(extra_user_content_parts=[])
    telemetry = RecordingTelemetry()
    provider = AstrBotContextProvider(
        SlowProbeEngine(),
        context,
        MagicMock(),
        MagicMock(),
        max_context_chars=1200,
        telemetry=telemetry,
    )

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await provider.inject(event, request)
    elapsed = time.monotonic() - started

    assert elapsed < 0.24
    assert request.extra_user_content_parts == []
    assert ("context.skipped", "TimeoutError") in telemetry.events
    assert any(
        event == "context.skipped" and duration_ms is not None and duration_ms > 0
        for event, duration_ms in telemetry.durations
    )
