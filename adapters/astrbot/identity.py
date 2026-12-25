"""AstrBot identity, command marker, and timezone extraction."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

from ...core.engine import ContextStateEngine

COMMAND_HANDLED_EXTRA_KEY = "_context_state_command_handled"
DEFAULT_TIMEZONE = "UTC"


@dataclass(frozen=True, slots=True)
class EventIdentity:
    """Stable host-side identity extracted from one private message."""

    subject_id: str
    platform_id: str
    bot_id: str
    sender_id: str
    message_id: str
    idempotency_key: str


def resolve_event_identity(event: AstrMessageEvent) -> EventIdentity | None:
    """Resolve a private message identity without using UMO or nicknames.

    Args:
        event: Incoming AstrBot event.

    Returns:
        Stable identity fields, or None for non-message/private/incomplete events.
    """
    if event.event_kind != "message" or not event.is_private_chat():
        return None
    platform_id = str(event.get_platform_id() or "")
    bot_id = str(event.get_self_id() or "")
    sender_id = str(event.get_sender_id() or "")
    message_id = str(getattr(event.message_obj, "message_id", "") or "")
    if not platform_id or not sender_id or not message_id:
        return None

    encoded_message = quote(message_id, safe="")
    idempotency_parts = [quote(platform_id, safe="")]
    if bot_id:
        idempotency_parts.append(quote(bot_id, safe=""))
    idempotency_parts.append(encoded_message)
    return EventIdentity(
        subject_id=subject_id_from(platform_id, sender_id),
        platform_id=platform_id,
        bot_id=bot_id,
        sender_id=sender_id,
        message_id=message_id,
        idempotency_key=":".join(idempotency_parts),
    )


def subject_id_from(platform_id: str, platform_user_id: str) -> str:
    """Build an encoded opaque subject ID from platform and user IDs."""
    return f"{quote(platform_id, safe='')}:{quote(platform_user_id, safe='')}"


def mark_command_handled(event: AstrMessageEvent) -> None:
    """Mark an event as consumed by this plugin's command path."""
    event.set_extra(COMMAND_HANDLED_EXTRA_KEY, True)


def was_command_handled(event: AstrMessageEvent) -> bool:
    """Return whether this plugin's command path already handled the event."""
    return bool(event.get_extra(COMMAND_HANDLED_EXTRA_KEY, False))


def resolve_event_timezone(
    context: Context,
    event: AstrMessageEvent,
) -> str:
    """Read the effective session timezone from AstrBot configuration.

    Args:
        context: AstrBot plugin context.
        event: Event whose UMO identifies the session configuration.

    Returns:
        Configured IANA timezone, or UTC only when no timezone was configured.
    """
    config = context.get_config(umo=event.unified_msg_origin) or {}
    return _timezone_from_config(config)


def resolve_default_timezone(context: Context) -> str:
    """Read the host default timezone for UMO-less service queries."""
    config = context.get_config() or {}
    return _timezone_from_config(config)


def _timezone_from_config(config: object) -> str:
    if not isinstance(config, dict):
        raise TypeError("AstrBot session configuration must be a mapping")
    value = config.get("timezone")
    if isinstance(value, str) and value.strip():
        return value
    return DEFAULT_TIMEZONE


async def resolve_effective_timezone(
    engine: ContextStateEngine,
    subject_id: str,
    context: Context,
    event: AstrMessageEvent,
) -> str:
    """Prefer a saved subject timezone over the current session timezone."""
    saved = await engine.get_subject_timezone(subject_id)
    if saved is not None:
        return saved
    return resolve_event_timezone(context, event)
