"""Фоновый мониторинг новых историй ВК и записей TikTok.

Механика «первый раз — все, потом только новые»:
- при добавлении пользователя в мониторинг ни одна история не помечена в БД;
- первый проход монитора отправляет все активные истории и помечает их;
- последующие проходы отправляют только те, которых нет в БД.

Важно: история/запись помечается просмотренной ТОЛЬКО после успешной
доставки (файл, фото или текстовая ссылка). Неудавшиеся отправки
перепробуются на следующем цикле.
"""
import asyncio
import html
import logging
from pathlib import Path
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from aiogram import Bot
from aiogram.types import FSInputFile, InputMediaPhoto

from core.config import Config
from core.database import Database
from core.media_downloader import MAX_FILE_SIZE, MediaDownloader
from core.tiktok_client import TikTokClient
from core.vk_client import VKClient
from utils.helpers import format_dt

logger = logging.getLogger(__name__)


class StoriesMonitor:
    """Планировщик проверки ВК и TikTok."""

    def __init__(self, bot: Bot, db: Database):
        self.bot = bot
        self.db = db
        self.vk_client = VKClient()
        self.tiktok_client = TikTokClient()
        self.downloader = MediaDownloader()
        self.scheduler = AsyncIOScheduler()
        self._semaphore = asyncio.Semaphore(4)  # ограничение параллельных отправок

    # ---------- Запуск / остановка ----------

    def start(self):
        self.scheduler.add_job(
            self.check_vk_stories,
            "interval",
            minutes=Config.VK_MONITOR_INTERVAL,
            id="vk_stories",
            max_instances=1,
            coalesce=True,
        )
        self.scheduler.add_job(
            self.check_tiktok,
            "interval",
            minutes=Config.TIKTOK_MONITOR_INTERVAL,
            id="tiktok",
            max_instances=1,
            coalesce=True,
        )
        self.scheduler.start()
        logger.info(
            "Монитор запущен: ВК каждые %d мин, TikTok каждые %d мин",
            Config.VK_MONITOR_INTERVAL,
            Config.TIKTOK_MONITOR_INTERVAL,
        )

    def stop(self):
        self.scheduler.shutdown(wait=False)

    # ---------- Проверка историй ВК ----------

    async def check_vk_stories(self):
        """Проверить новые истории ВК у всех подписчиков бота."""
        try:
            users = await self.db.get_all_users()
            for user in users:
                tg_user_id = user["id"]
                tracked = await self.db.get_tracked_users(tg_user_id)
                for item in tracked:
                    await self._check_vk_for_user(tg_user_id, item)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Ошибка в цикле проверки ВК: %s", exc)

    async def _check_vk_for_user(self, tg_user_id: int, tracked: dict):
        vk_user_id = tracked["vk_user_id"]
        username = tracked["vk_username"] or str(vk_user_id)
        stories = await asyncio.to_thread(self.vk_client.get_stories, vk_user_id)
        if stories:
            logger.info("ВК %s: активных историй %d", username, len(stories))

        for story in stories:
            story_id = story["id"]
            if await self.db.has_viewed_story(tg_user_id, vk_user_id, story_id):
                continue
            sent = await self._send_vk_story(tg_user_id, username, story)
            if sent:
                await self.db.mark_story_viewed(tg_user_id, vk_user_id, story_id)

    async def _send_vk_story(self, tg_user_id: int, username: str, story: dict) -> bool:
        """Отправить историю ВК. True — доставлено (файлом/фото/ссылкой).

        Отметка «просмотрено» делается вызывающим кодом только если
        сюда вернулось True.
        """
        async with self._semaphore:
            media_url = story.get("media_url") or ""
            caption = (
                f"📸 <b>Новая история</b> — {username}\n"
                f"🕐 {format_dt(story.get('date'))}\n"
                f"👀 Просмотров: {story.get('replies', 0)}"
            )
            is_video = story.get("type") == "video" or media_url.lower().endswith(
                (".mp4", ".webm", ".mov")
            )
            file_path = None
            try:
                if is_video:
                    # Видео шлём файлом: Telegram не всегда может скачать
                    # контент с CDN ВК по прямой ссылке
                    file_path = await asyncio.to_thread(self.downloader.download, media_url)
                    if file_path and file_path.stat().st_size <= MAX_FILE_SIZE:
                        await self.bot.send_video(
                            chat_id=tg_user_id, video=FSInputFile(file_path), caption=caption,
                            supports_streaming=True,
                        )
                        return True
                    logger.warning(
                        "Не удалось скачать видео истории ВК %s (id=%s) — %s",
                        username, story.get("id"),
                        "слишком большой файл" if file_path else "не получен файл",
                    )
                    # Fallback: текстовая ссылка на оригинал (тоже доставка)
                    await self.bot.send_message(
                        chat_id=tg_user_id,
                        text=caption + f"\n🔗 <a href=\"{html.escape(media_url, quote=True)}\">Смотреть оригинал</a>",
                    )
                    return True

                if media_url:
                    # Фото тоже скачиваем в файл — прямая ссылка CDN ВК
                    # может не открыться Telegram'ом
                    file_path = await asyncio.to_thread(self.downloader.download, media_url)
                    if file_path and file_path.stat().st_size <= MAX_FILE_SIZE:
                        await self.bot.send_photo(
                            chat_id=tg_user_id, photo=FSInputFile(file_path), caption=caption
                        )
                        return True
                    # Не удалось скачать — пробуем отправить по URL
                    await self.bot.send_photo(chat_id=tg_user_id, photo=media_url, caption=caption)
                    return True

                await self.bot.send_message(chat_id=tg_user_id, text=caption)
                return True
            except Exception as exc:  # noqa: BLE001
                logger.warning("Не удалось отправить историю ВК %s: %s", username, exc)
                return False
            finally:
                if file_path:
                    self.downloader.cleanup(file_path)

    # ---------- Проверка записей TikTok ----------

    async def check_tiktok(self):
        """Проверить новые записи TikTok у всех подписчиков бота."""
        try:
            users = await self.db.get_all_users()
            for user in users:
                tg_user_id = user["id"]
                tracked = await self.db.get_tracked_tiktok(tg_user_id)
                for item in tracked:
                    await self._check_tiktok_for_user(tg_user_id, item)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Ошибка в цикле проверки TikTok: %s", exc)

    async def _check_tiktok_for_user(self, tg_user_id: int, tracked: dict):
        username = tracked["tiktok_username"]
        videos = await asyncio.to_thread(self.tiktok_client.get_user_videos, username)
        if videos:
            logger.info("TikTok %s: записей получено %d", username, len(videos))

        for video in videos:
            video_id = video["id"]
            if await self.db.has_viewed_video(tg_user_id, username, video_id):
                continue
            sent = await self._send_tiktok_post(tg_user_id, username, video)
            if sent:
                await self.db.mark_video_viewed(tg_user_id, username, video_id)

    async def _send_tiktok_post(self, tg_user_id: int, username: str, video: dict) -> bool:
        """Отправить запись TikTok. True — доставлено (файлом/фото/ссылкой).

        Фото-пост или видео определяется по странице ролика
        (get_post_detail: imagePost.images у фото, video.playAddr у видео).
        Плоский листинг yt-dlp не отличает фото-посты от видео, поэтому
        детали запрашиваются для каждой НОВОЙ записи (1 HTML-запрос).
        Если страница недоступна (бот-защита) — работаем по данным листинга.
        """
        async with self._semaphore:
            video_id = video.get("id", "")
            # Уточняем тип и актуальное описание записи
            detail = await asyncio.to_thread(
                self.tiktok_client.get_post_detail, username, video_id
            )
            desc = ((detail or {}).get("desc") or video.get("desc") or "").strip()[:200]
            caption = f"🎵 <b>TikTok</b> — {username}\n"
            if desc:
                caption += f"💬 {desc}\n"
            caption += f"🕐 {format_dt((detail or {}).get('create_time') or video.get('create_time'))}"

            images = (detail or {}).get("images") or []
            file_path = None
            try:
                if images:
                    # Фото-пост: файлы → URL → текстовая ссылка
                    return await self._send_tiktok_images(
                        tg_user_id, username, video_id, images, caption
                    )

                # Без imagePost считаем запись видео
                # Видео шлём файлом, если удалось скачать. Если нет —
                # ссылка на страницу ролика (тоже считается доставкой).
                file_path = await self._download_tiktok_video(username, video)
                if file_path:
                    size = file_path.stat().st_size
                    if size <= MAX_FILE_SIZE:
                        await self.bot.send_video(
                            chat_id=tg_user_id, video=FSInputFile(file_path), caption=caption,
                            supports_streaming=True,
                        )
                        return True
                    logger.warning(
                        "TikTok %s: видео %s больше %d МБ — отправка ссылкой",
                        username, video_id, MAX_FILE_SIZE // (1024 * 1024),
                    )

                # Страница ролика (CDN-ссылка из листинга быстро истекает
                # и может быть недоступна Telegram'у)
                video_url = f"https://www.tiktok.com/@{username}/video/{video_id}"
                link_html = (
                    f'\n🔗 <a href="{html.escape(video_url, quote=True)}">Смотреть на TikTok</a>'
                    if video_id else ""
                )
                await self.bot.send_message(chat_id=tg_user_id, text=caption + link_html)
                return True
            except Exception as exc:  # noqa: BLE001
                logger.warning("Не удалось отправить запись TikTok %s: %s", username, exc)
                return False
            finally:
                if file_path:
                    self.downloader.cleanup(file_path)

    async def _send_tiktok_images(
        self, tg_user_id: int, username: str, video_id: str,
        images: list[str], caption: str,
    ) -> bool:
        """Отправить фото-пост TikTok. True — доставлено.

        Цепочка доставки: локальные файлы → прямые URL → текстовая ссылка.
        Ссылки CDN TikTok подписаны и быстро истекают, поэтому Telegram
        часто не может скачать их сам — файлы загружаются локально.
        """
        # Скачиваем изображения (не больше 10 — лимит send_media_group)
        downloaded: list[Path] = []
        try:
            for url in images[:10]:
                path = await asyncio.to_thread(self.downloader.download, url)
                if path and path.stat().st_size > 0:
                    downloaded.append(path)
                elif path:
                    self.downloader.cleanup(path)

            if downloaded:
                logger.info(
                    "TikTok %s (%s): фото-пост доставлен файлами (%d шт)",
                    username, video_id, len(downloaded),
                )
                if len(downloaded) == 1:
                    await self.bot.send_photo(
                        chat_id=tg_user_id, photo=FSInputFile(downloaded[0]), caption=caption
                    )
                else:
                    media = [
                        InputMediaPhoto(
                            media=FSInputFile(p), caption=caption if i == 0 else None
                        )
                        for i, p in enumerate(downloaded)
                    ]
                    await self.bot.send_media_group(chat_id=tg_user_id, media=media)
                return True

            # Не скачалось локально — пробуем прямой ссылкой (может не сработать:
            # подписанные CDN-URL быстро истекают, у Telegram бывают проблемы)
            if images:
                logger.warning(
                    "TikTok %s (%s): файлы не получены, отправка по URL (%d шт)",
                    username, video_id, len(images),
                )
                if len(images) == 1:
                    await self.bot.send_photo(chat_id=tg_user_id, photo=images[0], caption=caption)
                else:
                    media = [
                        InputMediaPhoto(media=url, caption=caption if i == 0 else None)
                        for i, url in enumerate(images[:10])
                    ]
                    await self.bot.send_media_group(chat_id=tg_user_id, media=media)
                return True

            raise RuntimeError("нет доступных изображений")
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Фото TikTok %s (%s) не доставлены файлом/URL: %s — отправляем ссылкой",
                username, video_id, exc,
            )
            video_url = f"https://www.tiktok.com/@{username}/video/{video_id}"
            link_html = (
                f'\n🔗 <a href="{html.escape(video_url, quote=True)}">Смотреть на TikTok</a>'
                if video_id else ""
            )
            await self.bot.send_message(chat_id=tg_user_id, text=caption + link_html)
            return True
        finally:
            for path in downloaded:
                self.downloader.cleanup(path)

    async def _download_tiktok_video(self, username: str, video: dict) -> Optional[Path]:
        """Скачать видео TikTok через yt-dlp (страницу ролика).

        Ссылка video_url из плоского листинга — это страница ролика,
        а не CDN, поэтому прямой загрузки по ней нет (yt-dlp сам
        разрешает страницу; если TikTok отвечает бот-защитой —
        вернётся None и запись уйдёт ссылкой).
        """
        video_id = video.get("id", "")
        try:
            return await asyncio.to_thread(
                self.tiktok_client.download_video, username, video_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Скачивание TikTok %s (%s) упало: %s", username, video_id, exc)
            return None
