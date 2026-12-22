"""Private message observation adapter for AstrBot."""

from __future__ import annotations

import uuid

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

from ...core.engine import ContextStateEngine
from ...core.models import ObservationSaveResult
from ...domains.temporal import TemporalExtractor
from .identity import (
    resolve_effective_timezone,
    resolve_event_identity,
    was_command_handled,
)


class AstrBotObservationHandler:
    """Convert private AstrBot messages into persisted Observations."""

    def __init__(
        self,
        engine: ContextStateEngine,
        context: Context,
        extractor: TemporalExtractor,
    ) -> None:
        self._engine = engine
        self._context = context
        self._extractor = extractor

    async def observe(self, event: AstrMessageEvent) -> ObservationSaveResult | None:
        """Extract and persist one Observation when appropriate.

        Args:
            event: Incoming AstrBot message event.

        Returns:
            The Engine save result, or None when the event is ignored.
        """
        if was_command_handled(event):
            return None
        identity = resolve_event_identity(event)
        if identity is None:
            return None

        observation = self._extractor.extract(
            event.message_str,
            subject_id=identity.subject_id,
            observation_id=uuid.uuid4().hex,
            source_id=identity.message_id,
            idempotency_key=identity.idempotency_key,
        )
        if observation is None:
            return None

        timezone = await resolve_effective_timezone(
            self._engine,
            identity.subject_id,
            self._context,
            event,
        )
        return await self._engine.observe(
            identity.subject_id,
            observation,
            timezone=timezone,
        )
