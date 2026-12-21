"""Read-only status command formatting for AstrBot."""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

from ...core.engine import ContextStateEngine
from ...core.models import StateProjection
from .identity import resolve_event_identity, resolve_event_timezone

_QUERY_TIMEOUT_SECONDS = 2.0
_BASIS_LABELS = {
    "explicit_fact": "用户明确表达",
    "conflict": "明确事实之间存在冲突",
    "none": "暂无有效明确状态",
    "baseline": "用户确认的长期基线",
    "inference": "基于规则的推导",
}


class StatusCommandHandler:
    """Read and format the current user's Temporal state."""

    def __init__(
        self,
        engine: ContextStateEngine,
        context: Context,
    ) -> None:
        self._engine = engine
        self._context = context

    async def render_status(self, event: AstrMessageEvent) -> str:
        """Render a read-only status reply for the current private subject.

        Args:
            event: Event that triggered the status command.

        Returns:
            Human-readable status text.

        Raises:
            ValueError: If the command is used without a valid private identity.
        """
        identity = resolve_event_identity(event)
        if identity is None:
            return "状态查询仅支持具有有效身份的私聊消息。"
        timezone = resolve_event_timezone(self._context, event)
        async with asyncio.timeout(_QUERY_TIMEOUT_SECONDS):
            snapshot = await self._engine.get_context(
                identity.subject_id,
                domains=["temporal"],
                timezone=timezone,
            )
        projection = snapshot.projections.get("temporal")
        if projection is None:
            return "当前状态：unknown\n依据：暂无有效明确状态"
        return self._format_projection(projection, timezone)

    @classmethod
    def _format_projection(
        cls,
        projection: StateProjection,
        timezone: str,
    ) -> str:
        lines = [
            f"当前状态：{projection.state}",
            (
                "状态维度："
                + (
                    ", ".join(
                        f"{key}={value}"
                        for key, value in sorted(projection.attributes.items())
                    )
                    or "无"
                )
            ),
            f"依据：{_BASIS_LABELS.get(projection.basis or '', '未知')}",
            f"生成时间：{cls._format_time(projection.as_of, timezone)}",
            f"时区：{timezone}",
        ]
        if projection.valid_until is not None:
            lines.append(
                f"有效期至：{cls._format_time(projection.valid_until, timezone)}"
            )
        if projection.uncertainty:
            lines.append(f"不确定性：{projection.uncertainty}")
        return "\n".join(lines)

    @staticmethod
    def _format_time(value: datetime | None, timezone: str) -> str:
        if value is None:
            return "未知"
        local = value.astimezone(ZoneInfo(timezone))
        return f"{local.strftime('%Y-%m-%d %H:%M')} {timezone}"
