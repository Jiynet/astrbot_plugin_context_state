"""Temporal context delivery adapter for native AstrBot Runtime."""

from __future__ import annotations

import asyncio

from astrbot.api.agents import TextPart
from astrbot.api.event import AstrMessageEvent
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context

from ...core.delivery import (
    ContextDeliveryPolicy,
    DeliveryInput,
)
from ...core.engine import ContextStateEngine
from ...core.observability import NullTelemetry, TelemetrySink
from .identity import (
    resolve_effective_timezone,
    resolve_event_identity,
    was_command_handled,
)
from .renderer import TemporalContextRenderer

_DELIVERY_FINGERPRINTS_EXTRA_KEY = "_context_state_delivery_fingerprints"
_ENGINE_TIMEOUT_SECONDS = 2.0


class AstrBotContextProvider:
    """Query, decide, render, and append temporary Temporal context."""

    def __init__(
        self,
        engine: ContextStateEngine,
        context: Context,
        policy: ContextDeliveryPolicy,
        renderer: TemporalContextRenderer,
        *,
        max_context_chars: int,
        telemetry: TelemetrySink | None = None,
    ) -> None:
        self._engine = engine
        self._context = context
        self._policy = policy
        self._renderer = renderer
        self._max_context_chars = max_context_chars
        self._telemetry = telemetry or NullTelemetry()

    async def inject(
        self,
        event: AstrMessageEvent,
        request: ProviderRequest,
    ) -> bool:
        """Append at most one temporary context card to a native request.

        Args:
            event: Current AstrBot event.
            request: Provider request for the current Agent turn.

        Returns:
            Whether a temporary content part was appended.
        """
        if was_command_handled(event):
            self._telemetry.record(
                "context.skipped",
                domain="temporal",
                reason_code="command",
                schema_version=1,
            )
            return False
        if not self._uses_native_runtime(event):
            self._telemetry.record(
                "context.skipped",
                domain="temporal",
                reason_code="runtime_unsupported",
                schema_version=1,
            )
            return False
        identity = resolve_event_identity(event)
        if identity is None:
            self._telemetry.record(
                "context.skipped",
                domain="temporal",
                reason_code="identity_unavailable",
                schema_version=1,
            )
            return False

        try:
            async with asyncio.timeout(_ENGINE_TIMEOUT_SECONDS):
                timezone = await resolve_effective_timezone(
                    self._engine,
                    identity.subject_id,
                    self._context,
                    event,
                )
                snapshot = await self._engine.get_context(
                    identity.subject_id,
                    domains=["temporal"],
                    timezone=timezone,
                )
            previous = self._previous_fingerprints(event)
            decision = self._policy.decide(
                DeliveryInput(
                    snapshot=snapshot,
                    current_message=event.message_str,
                    runtime_capabilities=frozenset({"extra_user_content_parts"}),
                    char_budget=self._max_context_chars,
                    previous_fingerprints=previous,
                    turn_id=(
                        str(event.get_extra("turn_id"))
                        if event.get_extra("turn_id") is not None
                        else None
                    ),
                )
            )
            if not decision.should_inject or decision.payload is None:
                self._telemetry.record(
                    "context.skipped",
                    subject_id=identity.subject_id,
                    domain="temporal",
                    reason_code=decision.reason,
                    schema_version=1,
                )
                return False
            rendered = self._renderer.render(
                decision.payload,
                self._max_context_chars,
            )
            if not rendered:
                self._telemetry.record(
                    "context.skipped",
                    subject_id=identity.subject_id,
                    domain="temporal",
                    reason_code="renderer_or_budget",
                    schema_version=1,
                )
                return False
            if (
                was_command_handled(event)
                or resolve_event_identity(event) is None
                or not self._uses_native_runtime(event)
            ):
                self._telemetry.record(
                    "context.skipped",
                    subject_id=identity.subject_id,
                    domain="temporal",
                    reason_code="guard_failed",
                    schema_version=1,
                )
                return False

            request.extra_user_content_parts.append(
                TextPart(text=rendered).mark_as_temp()
            )
            if decision.fingerprint is not None:
                event.set_extra(
                    _DELIVERY_FINGERPRINTS_EXTRA_KEY,
                    tuple(sorted(previous | {decision.fingerprint})),
                )
            self._telemetry.record(
                "context.injected",
                subject_id=identity.subject_id,
                domain="temporal",
                schema_version=1,
            )
            return True
        except Exception as exc:
            self._telemetry.record(
                "context.skipped",
                subject_id=identity.subject_id,
                domain="temporal",
                reason_code=type(exc).__name__,
                schema_version=1,
            )
            raise

    def _uses_native_runtime(self, event: AstrMessageEvent) -> bool:
        try:
            config = self._context.get_config(umo=event.unified_msg_origin) or {}
        except Exception:
            return False
        if not isinstance(config, dict):
            return False
        agent_config = config.get("agent") or {}
        if not isinstance(agent_config, dict):
            return False
        runtime = agent_config.get("runtime") or "astrbot"
        return runtime == "astrbot"

    @staticmethod
    def _previous_fingerprints(event: AstrMessageEvent) -> frozenset[str]:
        stored = event.get_extra(_DELIVERY_FINGERPRINTS_EXTRA_KEY, ())
        if not isinstance(stored, tuple | list):
            return frozenset()
        return frozenset(item for item in stored if isinstance(item, str))
