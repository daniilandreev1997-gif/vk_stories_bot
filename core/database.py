"""Работа с базой данных SQLite (aiosqlite)."""
import json
import logging
from pathlib import Path
from typing import Optional

import aiosqlite

from core.config import Config

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT,
    added_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tracked_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_user_id INTEGER NOT NULL,
    vk_user_id INTEGER NOT NULL,
    vk_username TEXT,
    added_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(tg_user_id, vk_user_id)
);

CREATE TABLE IF NOT EXISTS vk_wall_positions (
    tracked_id INTEGER PRIMARY KEY REFERENCES tracked_users(id) ON DELETE CASCADE,
    last_post_id INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS viewed_stories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_user_id INTEGER NOT NULL,
    vk_user_id INTEGER NOT NULL,
    story_id TEXT NOT NULL,
    viewed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(tg_user_id, vk_user_id, story_id)
);

CREATE TABLE IF NOT EXISTS tracked_tiktok (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_user_id INTEGER NOT NULL,
    tiktok_username TEXT NOT NULL,
    added_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(tg_user_id, tiktok_username)
);

CREATE TABLE IF NOT EXISTS viewed_tiktok_videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_user_id INTEGER NOT NULL,
    tiktok_username TEXT NOT NULL,
    video_id TEXT NOT NULL,
    viewed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(tg_user_id, tiktok_username, video_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS vk_profile_snapshots (
    tracked_id INTEGER PRIMARY KEY
        REFERENCES tracked_users(id) ON DELETE CASCADE,
    tg_user_id INTEGER NOT NULL,
    vk_user_id INTEGER NOT NULL,
    fields TEXT NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""


# Settings keys persisted via the generic key/value table.
SETTING_VK_TOKEN = "vk_api_token"
SETTING_VK_INTERVAL = "vk_interval_minutes"


class Database:
    """Асинхронная обёртка над SQLite."""

    def __init__(self, db_path=None):
        self.db_path = db_path or str(Config.DB_PATH)
        self.db: Optional[aiosqlite.Connection] = None

    async def connect(self):
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        connection = await aiosqlite.connect(self.db_path)
        try:
            connection.row_factory = aiosqlite.Row
            await connection.execute("PRAGMA foreign_keys = ON")
            await connection.executescript(SCHEMA)
            await connection.commit()
        except BaseException:
            await connection.close()
            raise
        self.db = connection
        logger.info("Database connected: %s", self.db_path)

    async def close(self):
        if self.db:
            await self.db.close()

    # ---------- Пользователи бота ----------

    async def upsert_user(self, user_id: int, username: Optional[str] = None):
        """Добавить/обновить пользователя бота."""
        await self.db.execute(
            "INSERT INTO users (id, username) VALUES (?, ?) "
            "ON CONFLICT(id) DO UPDATE SET username = excluded.username",
            (user_id, username),
        )
        await self.db.commit()

    async def get_user(self, user_id: int) -> Optional[dict]:
        async with self.db.execute("SELECT * FROM users WHERE id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def get_all_users(self) -> list[dict]:
        async with self.db.execute("SELECT id FROM users") as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ---------- Отслеживаемые пользователи ВК ----------

    async def add_tracked_user(self, tg_user_id: int, vk_user_id: int, vk_username: str) -> bool:
        """Добавить пользователя ВК в мониторинг. True — добавлен, False — уже был."""
        try:
            await self.db.execute(
                "INSERT INTO tracked_users (tg_user_id, vk_user_id, vk_username) "
                "VALUES (?, ?, ?)",
                (tg_user_id, vk_user_id, vk_username),
            )
            await self.db.commit()
            return True
        except aiosqlite.IntegrityError:
            return False

    async def get_tracked_users(self, tg_user_id: int) -> list[dict]:
        async with self.db.execute(
            "SELECT * FROM tracked_users WHERE tg_user_id = ?", (tg_user_id,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_all_tracked(self) -> list[dict]:
        async with self.db.execute("SELECT * FROM tracked_users") as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_vk_wall_position(self, tracked_id: int) -> int | None:
        async with self.db.execute(
            "SELECT last_post_id FROM vk_wall_positions WHERE tracked_id = ?",
            (tracked_id,),
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row is not None else None

    async def set_vk_wall_position(self, tracked_id: int, post_id: int) -> None:
        await self.db.execute(
            "INSERT INTO vk_wall_positions (tracked_id, last_post_id) "
            "SELECT id, ? FROM tracked_users WHERE id = ? "
            "ON CONFLICT(tracked_id) DO UPDATE SET last_post_id = "
            "MAX(vk_wall_positions.last_post_id, excluded.last_post_id)",
            (post_id, tracked_id),
        )
        await self.db.commit()

    async def remove_tracked_user(self, tg_user_id: int, vk_user_id: int) -> bool:
        cur = await self.db.execute(
            "DELETE FROM tracked_users WHERE tg_user_id = ? AND vk_user_id = ?",
            (tg_user_id, vk_user_id),
        )
        await self.db.commit()
        return cur.rowcount > 0
    async def clear_tracked_users(self, tg_user_id: int):
        await self.db.execute(
            "DELETE FROM tracked_users WHERE tg_user_id = ?", (tg_user_id,)
        )
        await self.db.commit()

    # ---------- Просмотренные истории ВК ----------

    async def has_viewed_story(self, tg_user_id: int, vk_user_id: int, story_id: str) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM viewed_stories "
            "WHERE tg_user_id = ? AND vk_user_id = ? AND story_id = ?",
            (tg_user_id, vk_user_id, story_id),
        ) as cur:
            row = await cur.fetchone()
        return row is not None

    async def mark_story_viewed(self, tg_user_id: int, vk_user_id: int, story_id: str):
        try:
            await self.db.execute(
                "INSERT INTO viewed_stories (tg_user_id, vk_user_id, story_id) "
                "VALUES (?, ?, ?)",
                (tg_user_id, vk_user_id, story_id),
            )
            await self.db.commit()
        except aiosqlite.IntegrityError:
            pass

    async def reset_viewed_stories(self, tg_user_id: int, vk_user_id: int):
        """Сброс истории просмотра (чтобы снова показать все доступные истории)."""
        await self.db.execute(
            "DELETE FROM viewed_stories WHERE tg_user_id = ? AND vk_user_id = ?",
            (tg_user_id, vk_user_id),
        )
        await self.db.commit()

    # ---------- Отслеживаемые пользователи TikTok ----------

    async def add_tracked_tiktok(self, tg_user_id: int, username: str) -> bool:
        try:
            await self.db.execute(
                "INSERT INTO tracked_tiktok (tg_user_id, tiktok_username) VALUES (?, ?)",
                (tg_user_id, username),
            )
            await self.db.commit()
            return True
        except aiosqlite.IntegrityError:
            return False

    async def get_tracked_tiktok(self, tg_user_id: int) -> list[dict]:
        async with self.db.execute(
            "SELECT * FROM tracked_tiktok WHERE tg_user_id = ?", (tg_user_id,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_all_tracked_tiktok(self) -> list[dict]:
        async with self.db.execute("SELECT * FROM tracked_tiktok") as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def remove_tracked_tiktok(self, tg_user_id: int, username: str) -> bool:
        cur = await self.db.execute(
            "DELETE FROM tracked_tiktok WHERE tg_user_id = ? AND tiktok_username = ?",
            (tg_user_id, username),
        )
        await self.db.commit()
        return cur.rowcount > 0

    async def clear_tracked_tiktok(self, tg_user_id: int):
        await self.db.execute(
            "DELETE FROM tracked_tiktok WHERE tg_user_id = ?", (tg_user_id,)
        )
        await self.db.commit()

    # ---------- Просмотренные видео TikTok ----------

    async def has_viewed_video(self, tg_user_id: int, username: str, video_id: str) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM viewed_tiktok_videos "
            "WHERE tg_user_id = ? AND tiktok_username = ? AND video_id = ?",
            (tg_user_id, username, video_id),
        ) as cur:
            row = await cur.fetchone()
        return row is not None

    async def mark_video_viewed(self, tg_user_id: int, username: str, video_id: str):
        try:
            await self.db.execute(
                "INSERT INTO viewed_tiktok_videos (tg_user_id, tiktok_username, video_id) "
                "VALUES (?, ?, ?)",
                (tg_user_id, username, video_id),
            )
            await self.db.commit()
        except aiosqlite.IntegrityError:
            pass

    async def reset_viewed_videos(self, tg_user_id: int, username: str):
        await self.db.execute(
            "DELETE FROM viewed_tiktok_videos WHERE tg_user_id = ? AND tiktok_username = ?",
            (tg_user_id, username),
        )
        await self.db.commit()

    # ---------- VK settings (key/value) ----------

    async def get_setting(self, key: str) -> Optional[str]:
        """Read a setting value. None means not set."""
        async with self.db.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        return row["value"] if row else None

    async def set_setting(self, key: str, value: Optional[str]):
        """Persist a setting. None/empty deletes the row."""
        if value is None or value == "":
            await self.db.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            await self.db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        await self.db.commit()

    async def get_vk_settings(self) -> tuple[Optional[str], Optional[int]]:
        """Return (token, interval minutes) from the database.

        Unset values come back as None so callers can apply Config fallbacks.
        """
        token = (await self.get_setting(SETTING_VK_TOKEN) or "").strip() or None

        raw_interval = await self.get_setting(SETTING_VK_INTERVAL)
        interval: Optional[int] = None
        if raw_interval is not None:
            try:
                parsed = int(raw_interval)
            except (TypeError, ValueError):
                logger.warning("Настройка %s повреждена — игнорирую", SETTING_VK_INTERVAL)
            else:
                # Only the accepted 1..1440 minute range is surfaced.
                if 1 <= parsed <= 1440:
                    interval = parsed
                else:
                    logger.warning(
                        "Настройка %s вне диапазона 1..1440 — игнорирую",
                        SETTING_VK_INTERVAL,
                    )
        return token, interval

    async def set_vk_token(self, token: Optional[str]):
        """Persist the VK token. Empty string/None removes the stored value."""
        cleaned = (token or "").strip() or None
        await self.set_setting(SETTING_VK_TOKEN, cleaned)

    async def set_vk_interval_minutes(self, minutes: Optional[int]):
        """Persist the VK check interval in minutes. None removes the value."""
        if minutes is None:
            await self.set_setting(SETTING_VK_INTERVAL, None)
        else:
            await self.set_setting(SETTING_VK_INTERVAL, str(int(minutes)))

    # ---------- VK profile snapshots ----------
    #
    # Keyed by the tracked_users row id so removing a user (or removing and
    # re-adding) starts a fresh, silent baseline. The table lives in SCHEMA
    # and relies on the enabled FK cascade.

    async def get_vk_profile_snapshot(
        self, tg_user_id: int, vk_user_id: int
    ) -> Optional[dict]:
        """Return ``{"fields", "hidden", "_tracked_id"}`` or None if unknown.

        ``hidden`` lists fields the API stopped returning (privacy); their
        last known values are retained internally but must not be disclosed
        when a field becomes visible again.
        """
        async with self.db.execute(
            "SELECT s.tracked_id, s.fields FROM vk_profile_snapshots s "
            "JOIN tracked_users t ON t.id = s.tracked_id "
            "WHERE t.tg_user_id = ? AND t.vk_user_id = ?",
            (tg_user_id, vk_user_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["fields"])
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None

        # Backward-compatible: legacy rows stored the fields dict directly.
        if "fields" in payload and isinstance(payload.get("fields"), dict):
            fields = payload["fields"]
            hidden = payload.get("hidden")
        else:
            fields = payload
            hidden = None
        if hidden is None:
            hidden = []
        if not isinstance(hidden, list):
            hidden = []
        return {
            "fields": fields,
            "hidden": [str(key) for key in hidden],
            "_tracked_id": row["tracked_id"],
        }

    async def set_vk_profile_snapshot(
        self,
        tracked_id: int,
        tg_user_id: int,
        vk_user_id: int,
        fields: dict,
        hidden: Optional[list[str]] = None,
    ) -> bool:
        """Persist the last successfully delivered profile baseline.

        Uses INSERT..SELECT so a concurrent remove of the tracked row is a
        no-op instead of an FK violation. Returns whether a row was written.
        """
        payload = json.dumps(
            {"fields": fields, "hidden": sorted(set(hidden or []))},
            ensure_ascii=False,
            sort_keys=True,
        )
        cur = await self.db.execute(
            "INSERT INTO vk_profile_snapshots "
            "(tracked_id, tg_user_id, vk_user_id, fields) "
            "SELECT id, ?, ?, ? FROM tracked_users "
            "WHERE id = ? AND tg_user_id = ? AND vk_user_id = ? "
            "ON CONFLICT(tracked_id) DO UPDATE SET fields = excluded.fields, "
            "updated_at = CURRENT_TIMESTAMP",
            (tg_user_id, vk_user_id, payload, tracked_id, tg_user_id, vk_user_id),
        )
        await self.db.commit()
        return cur.rowcount > 0
