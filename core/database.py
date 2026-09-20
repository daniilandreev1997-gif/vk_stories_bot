"""Работа с базой данных SQLite (aiosqlite)."""
import logging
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
"""


class Database:
    """Асинхронная обёртка над SQLite."""

    def __init__(self, db_path=None):
        self.db_path = db_path or str(Config.DB_PATH)
        self.db: Optional[aiosqlite.Connection] = None

    async def connect(self):
        self.db = await aiosqlite.connect(self.db_path)
        self.db.row_factory = aiosqlite.Row
        await self.db.executescript(SCHEMA)
        await self.db.commit()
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