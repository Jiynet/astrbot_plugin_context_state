from __future__ import annotations

from pathlib import Path
from typing import Protocol

import pytest

from astrbot.api.star import ServiceUnavailableError, StarTools, service_contract
from astrbot.api.util import get_astrbot_plugin_data_path
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope


@service_contract("phase0-echo")
class Phase0EchoService(Protocol):
    async def echo(self, text: str) -> str:
        """Return the provided text with the implementation label."""
        ...


class Phase0EchoServiceImpl:
    def __init__(self, label: str) -> None:
        self._label = label

    async def echo(self, text: str) -> str:
        return f"{self._label}:{text}"


def test_plugin_data_directory_uses_host_plugin_data_root() -> None:
    plugin_name = "astrbot_plugin_context_state"

    data_dir = StarTools.get_data_dir(plugin_name)

    expected = Path(get_astrbot_plugin_data_path()) / plugin_name
    assert data_dir == expected.resolve()
    assert data_dir.is_dir()


@pytest.mark.asyncio
async def test_service_registration_unload_and_reload_lifecycle() -> None:
    registry = PluginServiceRegistry()
    old_provider = StarMetadata(
        author="Jiynet",
        name="astrbot_plugin_context_state",
    )
    plugin_id = old_provider.plugin_id

    with plugin_scope(plugin_id), registry._lifecycle(old_provider):
        registry.provide(
            (Phase0EchoService, Phase0EchoServiceImpl("old")),
        )
        assert not registry.probe(plugin_id, "phase0-echo")

    assert registry.probe(plugin_id, "phase0-echo")
    old_handle = await registry.require(plugin_id, "phase0-echo", timeout=0)
    cached_echo = old_handle.echo
    assert await old_handle.echo("hello") == "old:hello"

    registry._remove(old_provider)
    assert not registry.probe(plugin_id, "phase0-echo")
    with pytest.raises(ServiceUnavailableError, match="unloaded"):
        await cached_echo("hello")

    new_provider = StarMetadata(
        author="Jiynet",
        name="astrbot_plugin_context_state",
    )
    with plugin_scope(plugin_id), registry._lifecycle(new_provider):
        registry.provide(
            (Phase0EchoService, Phase0EchoServiceImpl("new")),
        )

    new_handle = await registry.require(plugin_id, "phase0-echo", timeout=0)
    assert new_handle is not old_handle
    assert await new_handle.echo("hello") == "new:hello"


@pytest.mark.asyncio
async def test_failed_initialization_does_not_publish_service() -> None:
    registry = PluginServiceRegistry()
    provider = StarMetadata(
        author="Jiynet",
        name="phase0_failed_provider",
    )
    plugin_id = provider.plugin_id

    with pytest.raises(RuntimeError, match="initialization failed"):
        with plugin_scope(plugin_id), registry._lifecycle(provider):
            registry.provide(
                (Phase0EchoService, Phase0EchoServiceImpl("failed")),
            )
            assert not registry.probe(plugin_id, "phase0-echo")
            raise RuntimeError("initialization failed")

    assert not registry.probe(plugin_id, "phase0-echo")
    with pytest.raises(ServiceUnavailableError):
        await registry.require(plugin_id, "phase0-echo", timeout=0)
