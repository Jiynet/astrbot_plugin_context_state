"""AstrBot entry point for Context State Engine."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .adapters.astrbot.commands import StatusCommandHandler
from .adapters.astrbot.context_provider import AstrBotContextProvider
from .adapters.astrbot.event_handler import AstrBotObservationHandler
from .adapters.astrbot.identity import mark_command_handled, was_command_handled
from .adapters.astrbot.renderer import TemporalContextRenderer
from .adapters.astrbot.service import AstrBotContextStateService
from .adapters.astrbot.telemetry import AstrBotTelemetry
from .core import Clock, ContextStateEngine, SystemClock
from .core.delivery import DeterministicDeliveryPolicy
from .domains.temporal import (
    TemporalCorrector,
    TemporalDomainProcessor,
    TemporalExtractor,
    TemporalResolver,
)
from .domains.temporal.models import DOMAIN
from .infrastructure.sqlite import SqliteObservationRepository
from .service_protocol import ContextStateService

DEFAULT_MAX_CONTEXT_CHARS = 1200
MIN_CONTEXT_CHARS = 200
MAX_CONTEXT_CHARS = 4000


def _config_enabled(config: dict[str, Any]) -> bool:
    value = config.get("enabled", True)
    return value if isinstance(value, bool) else True


def _config_max_chars(config: dict[str, Any]) -> int:
    value = config.get("max_context_chars", DEFAULT_MAX_CONTEXT_CHARS)
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and MIN_CONTEXT_CHARS <= value <= MAX_CONTEXT_CHARS
    ):
        return value
    return DEFAULT_MAX_CONTEXT_CHARS


class ContextStatePlugin(Star):
    """Manage Temporal state and provide temporary model context."""

    def __init__(
        self,
        context: Context,
        config: dict[str, Any] | None = None,
        *,
        database_path: Path | str | None = None,
        clock: Clock | None = None,
    ) -> None:
        """Create the plugin without performing blocking I/O.

        Args:
            context: AstrBot plugin context.
            config: Plugin configuration supplied by AstrBot.
            database_path: Optional explicit database path for isolated tests.
            clock: Optional injectable clock.
        """
        super().__init__(context)
        self._config = config or {}
        self._enabled = _config_enabled(self._config)
        self._max_context_chars = _config_max_chars(self._config)
        self._database_path = Path(database_path) if database_path else None
        self._clock = clock or SystemClock()
        self._engine: ContextStateEngine | None = None
        self._observer: AstrBotObservationHandler | None = None
        self._context_provider: AstrBotContextProvider | None = None
        self._command_handler: StatusCommandHandler | None = None
        self._service: AstrBotContextStateService | None = None
        self._telemetry: AstrBotTelemetry | None = None

    async def initialize(self) -> None:
        """Initialize SQLite, Engine, and AstrBot adapters."""
        if not self._enabled:
            return

        engine: ContextStateEngine | None = None
        try:
            self._telemetry = AstrBotTelemetry(self.logger)
            path = (
                self._database_path
                if self._database_path is not None
                else StarTools.get_data_dir(self.name) / "context_state.sqlite3"
            )
            repository = SqliteObservationRepository(path)
            engine = ContextStateEngine(
                repository,
                self._clock,
                processors={DOMAIN: TemporalDomainProcessor()},
                resolvers={DOMAIN: TemporalResolver()},
                correctors={DOMAIN: TemporalCorrector()},
                telemetry=self._telemetry,
            )
            await engine.initialize()
            self._engine = engine
            extractor = TemporalExtractor()
            self._observer = AstrBotObservationHandler(
                engine,
                self.context,
                extractor,
            )
            self._context_provider = AstrBotContextProvider(
                engine,
                self.context,
                DeterministicDeliveryPolicy(),
                TemporalContextRenderer(),
                max_context_chars=self._max_context_chars,
                telemetry=self._telemetry,
            )
            self._command_handler = StatusCommandHandler(engine, self.context)
            self._service = AstrBotContextStateService(engine, self.context)
            self.context.service.provide((ContextStateService, self._service))
        except Exception:
            self.logger.exception("Context State Engine initialization failed")
            self._engine = None
            self._observer = None
            self._context_provider = None
            self._command_handler = None
            self._service = None
            if engine is not None:
                try:
                    await engine.close()
                except Exception:
                    self.logger.exception("Context State Engine cleanup failed")

    async def terminate(self) -> None:
        """Close Engine resources on reload, disable, or shutdown."""
        engine = self._engine
        self._engine = None
        self._observer = None
        self._context_provider = None
        self._command_handler = None
        self._service = None
        if engine is not None:
            try:
                await engine.close()
            except Exception:
                self.logger.exception("Context State Engine shutdown failed")

    @filter.command("状态", alias={"status"}, priority=100)
    async def status_command(self, event: AstrMessageEvent):
        """Show the current read-only Temporal state."""
        mark_command_handled(event)
        handler = self._command_handler
        if handler is None:
            yield event.plain_result("状态功能当前未启用或不可用。")
            return
        try:
            text = await handler.handle(event)
        except Exception:
            self.logger.exception("Context State status command failed")
            text = "暂时无法读取当前状态。"
        yield event.plain_result(text)

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE,
        priority=0,
    )
    async def observe_message(self, event: AstrMessageEvent) -> None:
        """Observe explicit Temporal phrases from private messages.

        Args:
            event: Incoming AstrBot event.
        """
        if was_command_handled(event):
            return
        observer = self._observer
        if observer is None:
            return
        try:
            await observer.observe(event)
        except Exception:
            self.logger.exception("Context State observation failed")

    @filter.on_llm_request(priority=0)
    async def inject_context(
        self,
        event: AstrMessageEvent,
        request: ProviderRequest,
    ) -> None:
        """Append temporary Temporal context before native model requests.

        Args:
            event: Incoming AstrBot event.
            request: Provider request being prepared for the current turn.
        """
        if was_command_handled(event):
            return
        provider = self._context_provider
        if provider is None:
            return
        try:
            await provider.inject(event, request)
        except Exception:
            self.logger.exception("Context State injection failed")
