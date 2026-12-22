"""Read-only and controlled Temporal command handling for AstrBot."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

from ...core.engine import ContextStateEngine
from ...core.errors import (
    BaselineCandidateNotFoundError,
    CorrectionError,
    ObservationValidationError,
)
from ...core.models import (
    BaselineChangeCandidate,
    StateCorrection,
    StateProjection,
)
from ...domains.temporal.models import DOMAIN
from .identity import (
    resolve_effective_timezone,
    resolve_event_identity,
)

_QUERY_TIMEOUT_SECONDS = 2.0
_BASIS_LABELS = {
    "explicit_fact": "用户明确表达",
    "exception": "用户明确临时例外",
    "correction": "用户主动修正",
    "conflict": "同优先级明确事实之间存在冲突",
    "none": "暂无有效明确状态",
    "baseline": "用户确认的长期基线推导（不代表现实已确认）",
    "inference": "基于规则的推导",
}
_EXPIRATION_BASIS_LABELS = {
    "explicit": "用户明确给出的结束时间",
    "baseline_schedule": "由已确认的长期作息推导",
    "default_ttl": "系统自动过期上限",
}
_ACTION_LABELS = {
    "created": "创建",
    "superseded": "覆盖",
    "revoked": "撤销",
    "corrected": "修正",
    "confirmed": "确认",
    "rejected": "拒绝",
}
_OBJECT_LABELS = {
    "state_fact": "状态事实",
    "state_exception": "临时例外",
    "state_baseline": "长期基线",
    "baseline_candidate": "基线候选",
}
_WEEKDAY_LABELS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


class StatusCommandHandler:
    """Handle status, history, correction, Baseline, and timezone commands."""

    def __init__(
        self,
        engine: ContextStateEngine,
        context: Context,
    ) -> None:
        self._engine = engine
        self._context = context

    async def handle(self, event: AstrMessageEvent) -> str:
        """Dispatch one `/状态` subcommand for the current subject."""
        identity = resolve_event_identity(event)
        if identity is None:
            return "状态命令仅支持具有有效身份的私聊消息。"
        args = self._command_args(event.message_str)
        command = args[0].casefold() if args else ""
        rest = args[1:]

        if not command:
            return await self._render_status(event, identity.subject_id)
        if command == "历史":
            timezone = await resolve_effective_timezone(
                self._engine,
                identity.subject_id,
                self._context,
                event,
            )
            return await self._render_history(identity.subject_id, timezone)
        if command == "修正":
            if not rest:
                return "用法：/状态 修正 <睡觉|清醒|工作|休息|撤销>"
            return await self._apply_correction(
                event,
                identity.subject_id,
                " ".join(rest),
            )
        if command == "确认":
            return await self._confirm_baseline(identity.subject_id)
        if command == "拒绝":
            return await self._reject_baseline(identity.subject_id)
        if command == "时区":
            if len(rest) != 1:
                return "用法：/状态 时区 <IANA 时区名>"
            return await self._set_timezone(identity.subject_id, rest[0])
        return (
            "用法：/状态 | /状态 历史 | /状态 修正 <状态> | "
            "/状态 确认 | /状态 拒绝 | /状态 时区 <IANA>"
        )

    async def _render_status(self, event: AstrMessageEvent, subject_id: str) -> str:
        timezone = await resolve_effective_timezone(
            self._engine,
            subject_id,
            self._context,
            event,
        )
        async with asyncio.timeout(_QUERY_TIMEOUT_SECONDS):
            snapshot = await self._engine.get_context(
                subject_id,
                domains=[DOMAIN],
                timezone=timezone,
            )
        lines: list[str] = []
        projection = snapshot.projections.get(DOMAIN)
        if projection is None:
            lines.extend(["当前状态：unknown", "依据：暂无有效明确状态"])
        else:
            lines.extend(self._format_projection(projection, timezone))
        candidate = await self._engine.get_pending_baseline_candidate(
            subject_id,
            DOMAIN,
        )
        if candidate is not None:
            lines.extend(
                [
                    "",
                    f"待确认长期作息：{self._format_schedule(candidate)}",
                    "使用 /状态 确认 或 /状态 拒绝 处理。",
                ]
            )
        return "\n".join(lines)

    async def _render_history(self, subject_id: str, timezone: str) -> str:
        audits = await self._engine.get_history(subject_id, DOMAIN, limit=10)
        if not audits:
            return "暂无状态历史。"
        lines = ["最近状态历史："]
        for index, audit in enumerate(audits, start=1):
            action = _ACTION_LABELS.get(audit.action, audit.action)
            object_label = _OBJECT_LABELS.get(audit.object_type, audit.object_type)
            lines.append(
                f"{index}. {self._format_time(audit.occurred_at, timezone)} "
                f"{action}{object_label}：{audit.reason}"
            )
        return "\n".join(lines)

    async def _apply_correction(
        self,
        event: AstrMessageEvent,
        subject_id: str,
        value: str,
    ) -> str:
        timezone = await resolve_effective_timezone(
            self._engine,
            subject_id,
            self._context,
            event,
        )
        normalized = value.strip()
        action = (
            "revoke_all"
            if normalized.casefold() in {"撤销", "unknown"}
            else "set_state"
        )
        correction = StateCorrection(
            id=uuid.uuid4().hex,
            subject_id=subject_id,
            domain=DOMAIN,
            action=action,
            state=normalized,
            reason=f"User command /状态 修正 {normalized}",
        )
        try:
            await self._engine.correct(
                subject_id,
                correction,
                timezone=timezone,
            )
        except CorrectionError:
            return "修正状态无效。可用：睡觉、清醒、工作、休息、撤销。"
        return "已应用状态修正。使用 /状态 查看当前状态。"

    async def _confirm_baseline(self, subject_id: str) -> str:
        try:
            baseline = await self._engine.confirm_baseline(subject_id, DOMAIN)
        except BaselineCandidateNotFoundError:
            return "当前没有待确认的长期作息变更。"
        return (
            f"已确认长期作息第 {baseline.version} 版："
            f"{self._format_value(baseline.value)}。"
        )

    async def _reject_baseline(self, subject_id: str) -> str:
        try:
            await self._engine.reject_baseline(subject_id, DOMAIN)
        except BaselineCandidateNotFoundError:
            return "当前没有待拒绝的长期作息变更。"
        return "已拒绝该长期作息变更，当前 Baseline 保持不变。"

    async def _set_timezone(self, subject_id: str, timezone: str) -> str:
        try:
            await self._engine.set_subject_timezone(subject_id, timezone)
        except ObservationValidationError:
            return "时区无效，请提供有效的 IANA 时区名，例如 Asia/Shanghai。"
        return f"已保存时区：{timezone}。"

    @classmethod
    def _format_projection(
        cls,
        projection: StateProjection,
        timezone: str,
    ) -> list[str]:
        status_label = (
            "预期状态" if projection.basis in {"baseline", "inference"} else "当前状态"
        )
        lines = [
            f"{status_label}：{projection.state}",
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
        primary_claim = next(
            (
                claim
                for claim in projection.claims
                if claim.state == projection.state and claim.basis == projection.basis
            ),
            None,
        )
        if primary_claim is not None and primary_claim.expiration_basis is not None:
            lines.append(
                "有效期性质："
                + _EXPIRATION_BASIS_LABELS.get(
                    primary_claim.expiration_basis,
                    "未知",
                )
            )
            if primary_claim.expiration_basis != "explicit":
                lines.append("结束时间：未确认")
            if (
                projection.state == "sleeping"
                and primary_claim.expiration_basis == "default_ttl"
            ):
                lines.append("起床时间：未知")
        if projection.uncertainty:
            lines.append(f"不确定性：{projection.uncertainty}")
        return lines

    @classmethod
    def _format_schedule(cls, candidate: BaselineChangeCandidate) -> str:
        return cls._format_value(candidate.proposed_value, timezone=candidate.timezone)

    @staticmethod
    def _format_value(value: dict[str, Any], timezone: str = "") -> str:
        weekdays = value.get("weekdays")
        if isinstance(weekdays, list) and weekdays == [0, 1, 2, 3, 4]:
            day_text = "周一至周五"
        elif isinstance(weekdays, list):
            day_text = "、".join(
                _WEEKDAY_LABELS[day]
                for day in weekdays
                if isinstance(day, int) and 0 <= day <= 6
            )
        else:
            day_text = "未知星期"
        start = value.get("start", "?")
        end = value.get("end", "?")
        suffix = f"（{timezone}）" if timezone else ""
        return f"{day_text} {start}-{end}{suffix}"

    @staticmethod
    def _format_time(value: datetime | None, timezone: str) -> str:
        if value is None:
            return "未知"
        local = value.astimezone(ZoneInfo(timezone))
        return f"{local.strftime('%Y-%m-%d %H:%M')} {timezone}"

    @staticmethod
    def _command_args(message: str) -> list[str]:
        tokens = message.strip().split()
        if not tokens:
            return []
        head = tokens[0].lstrip("/").casefold()
        if head in {"状态", "status"}:
            return tokens[1:]
        return tokens
