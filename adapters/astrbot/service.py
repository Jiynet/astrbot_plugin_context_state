"""AstrBot implementation of the read-only Context State service."""

from __future__ import annotations

import asyncio

from astrbot.api.star import Context

from ...core.engine import ContextStateEngine
from .identity import resolve_default_timezone, subject_id_from

_SERVICE_TIMEOUT_SECONDS = 2.0


class AstrBotContextStateService:
    """Expose JSON snapshots without exposing Engine or persistence objects."""

    def __init__(
        self,
        engine: ContextStateEngine,
        context: Context,
    ) -> None:
        self._engine = engine
        self._context = context

    async def get_context(
        self,
        platform_id: str,
        platform_user_id: str,
        domains: list[str] | None = None,
    ) -> dict[str, object]:
        """Return a read-only JSON-compatible ContextSnapshot."""
        if not isinstance(platform_id, str) or not platform_id.strip():
            raise ValueError("platform_id must be a non-empty string")
        if not isinstance(platform_user_id, str) or not platform_user_id.strip():
            raise ValueError("platform_user_id must be a non-empty string")
        if domains is not None and (
            not isinstance(domains, list)
            or any(not isinstance(domain, str) for domain in domains)
        ):
            raise ValueError("domains must be a list of strings or None")

        subject_id = subject_id_from(platform_id, platform_user_id)
        async with asyncio.timeout(_SERVICE_TIMEOUT_SECONDS):
            saved_timezone = await self._engine.get_subject_timezone(subject_id)
            timezone = saved_timezone or resolve_default_timezone(self._context)
            snapshot = await self._engine.get_context(
                subject_id,
                domains=domains,
                timezone=timezone,
            )
        return snapshot.to_dict()
