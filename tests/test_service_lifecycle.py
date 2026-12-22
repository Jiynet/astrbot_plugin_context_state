from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import cast
from unittest.mock import MagicMock

import pytest

from astrbot.api.star import Context, ServiceUnavailableError
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata, star_map
from astrbot.core.utils.plugin_scope import plugin_scope
from data.plugins.astrbot_plugin_context_state.adapters.astrbot.identity import (
    subject_id_from,
)
from data.plugins.astrbot_plugin_context_state.domains.temporal import (
    TemporalExtractor,
)
from data.plugins.astrbot_plugin_context_state.main import ContextStatePlugin
from data.plugins.astrbot_plugin_context_state.service_protocol import (
    ContextStateService,
)

PLUGIN_ID = "jiynet/astrbot_plugin_context_state"
SERVICE_ID = "context-state"


class FixedClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 12, 21, 15, 30, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current


def make_metadata() -> StarMetadata:
    return StarMetadata(
        author="Jiynet",
        name="astrbot_plugin_context_state",
        version="v1.0.0",
        desc="Context State Engine",
    )


def make_context(registry: PluginServiceRegistry) -> tuple[Context, dict]:
    config = {
        "enabled": True,
        "max_context_chars": 1200,
        "timezone": "Asia/Shanghai",
        "agent": {"runtime": "astrbot"},
    }
    context = MagicMock()
    context.get_config.return_value = config
    context.service = registry
    return cast(Context, context), config


@pytest.mark.asyncio
async def test_service_registers_returns_dto_and_recovers_after_reload(tmp_path):
    registry = PluginServiceRegistry()
    context, config = make_context(registry)
    module_name = ContextStatePlugin.__module__
    original_metadata = star_map.get(module_name)
    db_path = tmp_path / "state.sqlite3"
    clock = FixedClock()

    metadata = make_metadata()
    star_map[module_name] = metadata
    first = ContextStatePlugin(
        context,
        config=config,
        database_path=db_path,
        clock=clock,
    )
    metadata.star_cls = first
    with plugin_scope(metadata.plugin_id), registry._lifecycle(metadata):
        await first.initialize()

    assert registry.probe(PLUGIN_ID, SERVICE_ID)
    old_handle = await registry.require(PLUGIN_ID, SERVICE_ID, timeout=0)
    assert not hasattr(old_handle, "submit_observation")
    assert not hasattr(old_handle, "get_history")

    empty = await old_handle.get_context("lark-primary", "user-1", ["temporal"])
    assert empty["schema_version"] == 1
    assert empty["timezone"] == "Asia/Shanghai"
    assert empty["projections"]["temporal"]["state"] == "unknown"
    json.dumps(empty)

    engine = first._engine
    assert engine is not None
    subject_id = subject_id_from("lark-primary", "user-1")
    observation = TemporalExtractor().extract(
        "我睡了",
        subject_id=subject_id,
        observation_id="service-sleep",
        observed_at=clock.current,
        idempotency_key="service-message-1",
    )
    assert observation is not None
    await engine.observe(subject_id, observation, timezone="Asia/Shanghai")
    with_state = await old_handle.get_context(
        "lark-primary",
        "user-1",
        ["temporal"],
    )
    projection = with_state["projections"]["temporal"]
    assert projection["state"] == "sleeping"
    assert projection["basis"] == "explicit_fact"
    assert projection["evidence_ids"]
    json.dumps(with_state)

    with pytest.raises(ValueError):
        await old_handle.get_context("", "user-1")

    registry._remove(metadata)
    with pytest.raises(ServiceUnavailableError, match="unloaded"):
        await old_handle.get_context("lark-primary", "user-1")
    await first.terminate()

    replacement_metadata = make_metadata()
    replacement_metadata.star_cls = None
    star_map[module_name] = replacement_metadata
    replacement = ContextStatePlugin(
        context,
        config=config,
        database_path=db_path,
        clock=clock,
    )
    replacement_metadata.star_cls = replacement
    with (
        plugin_scope(replacement_metadata.plugin_id),
        registry._lifecycle(replacement_metadata),
    ):
        await replacement.initialize()

    new_handle = await registry.require(PLUGIN_ID, SERVICE_ID, timeout=0)
    assert new_handle is not old_handle
    restored = await new_handle.get_context(
        "lark-primary",
        "user-1",
        ["temporal"],
    )
    assert restored["projections"]["temporal"]["state"] == "sleeping"

    registry._remove(replacement_metadata)
    await replacement.terminate()
    if original_metadata is None:
        star_map.pop(module_name, None)
    else:
        star_map[module_name] = original_metadata


@pytest.mark.asyncio
async def test_failed_initialization_does_not_publish_service(tmp_path):
    registry = PluginServiceRegistry()
    context, config = make_context(registry)
    blocker = tmp_path / "file"
    blocker.write_text("not a directory", encoding="utf-8")
    module_name = ContextStatePlugin.__module__
    original_metadata = star_map.get(module_name)
    metadata = make_metadata()
    star_map[module_name] = metadata
    plugin = ContextStatePlugin(
        context,
        config=config,
        database_path=blocker / "state.sqlite3",
    )
    metadata.star_cls = plugin

    with plugin_scope(metadata.plugin_id), registry._lifecycle(metadata):
        await plugin.initialize()

    assert not registry.probe(PLUGIN_ID, SERVICE_ID)
    with pytest.raises(ServiceUnavailableError):
        await registry.require(PLUGIN_ID, SERVICE_ID, timeout=0)
    await plugin.terminate()
    registry._remove(metadata)
    if original_metadata is None:
        star_map.pop(module_name, None)
    else:
        star_map[module_name] = original_metadata
