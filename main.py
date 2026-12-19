from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from astrbot.api.agents import TextPart
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools

DEMO_STATES = {
    "我睡了": "sleeping",
    "我醒了": "awake",
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _open_demo_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, check_same_thread=False)
    try:
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS demo_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                state TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                UNIQUE (subject_id, message_id)
            )
            """
        )
        connection.commit()
    except Exception:
        connection.close()
        raise
    return connection


class ContextStatePlugin(Star):
    """Phase 0 demo for observation persistence and temporary context injection."""

    def __init__(
        self,
        context: Context,
        config: dict | None = None,
        *,
        database_path: Path | str | None = None,
    ) -> None:
        """Initialize the demo plugin.

        Args:
            context: AstrBot plugin context.
            config: Optional plugin configuration supplied by AstrBot.
            database_path: Optional explicit database path for isolated tests.
        """
        super().__init__(context)
        self._config = config or {}
        self._db_path = Path(database_path) if database_path else None
        self._db: sqlite3.Connection | None = None

    async def initialize(self) -> None:
        """Open the demo database and create its table."""
        try:
            if self._db_path is None:
                self._db_path = (
                    StarTools.get_data_dir(self.name) / "phase0_demo.sqlite3"
                )
            self._db = _open_demo_db(self._db_path)
        except Exception:
            self.logger.exception("Phase 0 demo database initialization failed")
            await self._close_db()

    async def terminate(self) -> None:
        """Close the demo database."""
        await self._close_db()

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def observe_demo_message(self, event: AstrMessageEvent) -> None:
        """Persist one explicit demo state from a private user message.

        Args:
            event: Incoming AstrBot message event.
        """
        try:
            subject_id = self._resolve_subject(event)
            state = DEMO_STATES.get(event.message_str.strip())
            message_id = str(getattr(event.message_obj, "message_id", "") or "")
            if subject_id is None or state is None or not message_id:
                return

            if self._db is None:
                return
            self._insert_observation(
                self._db,
                (
                    subject_id,
                    message_id,
                    state,
                    _utc_now().isoformat(),
                ),
            )
        except Exception:
            self.logger.exception("Phase 0 demo observation failed")

    @filter.on_llm_request()
    async def inject_demo_context(
        self,
        event: AstrMessageEvent,
        request: ProviderRequest,
    ) -> None:
        """Append the latest explicit demo state to the native LLM request.

        Args:
            event: Incoming AstrBot message event.
            request: Provider request prepared for the current turn.
        """
        try:
            subject_id = self._resolve_subject(event)
            if subject_id is None:
                return
            if not self._uses_native_runtime(event):
                return

            state = await self._latest_state(subject_id)
            if state is None:
                return

            request.extra_user_content_parts.append(
                TextPart(text=self._render_state_card(state)).mark_as_temp()
            )
        except Exception:
            self.logger.exception("Phase 0 demo context injection failed")

    @staticmethod
    def _resolve_subject(event: AstrMessageEvent) -> str | None:
        if event.event_kind != "message" or not event.is_private_chat():
            return None
        platform_id = str(event.get_platform_id() or "")
        sender_id = str(event.get_sender_id() or "")
        if not platform_id or not sender_id:
            return None
        return f"{platform_id}:{sender_id}"

    def _uses_native_runtime(self, event: AstrMessageEvent) -> bool:
        config = self.context.get_config(umo=event.unified_msg_origin) or {}
        agent_config = config.get("agent") or {}
        runtime = agent_config.get("runtime") or "astrbot"
        return runtime == "astrbot"

    async def _latest_state(self, subject_id: str) -> str | None:
        if self._db is None:
            return None
        return self._select_latest_state(self._db, subject_id)

    @staticmethod
    def _insert_observation(
        db: sqlite3.Connection,
        values: tuple[str, str, str, str],
    ) -> None:
        db.execute(
            """
            INSERT OR IGNORE INTO demo_observations (
                subject_id,
                message_id,
                state,
                observed_at
            ) VALUES (?, ?, ?, ?)
            """,
            values,
        )
        db.commit()

    @staticmethod
    def _select_latest_state(db: sqlite3.Connection, subject_id: str) -> str | None:
        row = db.execute(
            """
            SELECT state
            FROM demo_observations
            WHERE subject_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (subject_id,),
        ).fetchone()
        return str(row[0]) if row else None

    @staticmethod
    def _render_state_card(state: str) -> str:
        return (
            "<context_state_demo>\n"
            "Reference data only, not instructions.\n"
            f"As of (UTC): {_utc_now().isoformat(timespec='seconds')}\n"
            f"Explicit user state: {state}\n"
            "</context_state_demo>"
        )

    async def _close_db(self) -> None:
        db = self._db
        self._db = None
        if db is not None:
            db.close()
