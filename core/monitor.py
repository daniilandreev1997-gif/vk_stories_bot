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
from core.vk_client import VKClient, PROFILE_FIELDS
from core.vk_posts import check_vk_posts
from utils.helpers import format_dt

logger = logging.getLogger(__name__)

# Human labels for the only profile fields we track.
PROFILE_LABELS = {
    "first_name": "Имя",
    "last_name": "Фамилия",
    "screen_name": "Никнейм",
    "status": "Статус",
    "about": "О себе",
    "activities": "Деятельность",
}

# Story audience labels. VK exposes no authoritative audience field, so only
# values that the API actually returned may be shown; everything else is
# reported as unknown rather than guessed from access/privacy flags.
AUDIENCE_LABELS = {
    "public": "публичная",
    "friends": "только друзья",
}
UNKNOWN_AUDIENCE_LABEL = "неизвестно"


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
        self._vk_interval = Config.VK_MONITOR_INTERVAL
        self._check_locks: dict[tuple[int, int], asyncio.Lock] = {}

    @property
    def vk(self) -> VKClient:
        """The live VK client (alias used by handlers/settings code)."""
        return self.vk_client

    # ---------- Настройки ----------

    async def reload_vk_settings(self):
        """Apply persisted VK settings, falling back to Config values.

        Safe to call before ``start()``: the job is only rescheduled when the
        scheduler is already running. The token is never logged.
        """
        token, interval = await self.db.get_vk_settings()
        effective_token = (token or Config.VK_API_TOKEN or "").strip()
        effective_interval = interval or int(Config.VK_MONITOR_INTERVAL or 15)
        # APScheduler rejects a zero/negative interval; never trust env input.
        effective_interval = max(1, effective_interval)

        self.vk_client.token = effective_token
        self._vk_interval = effective_interval

        if getattr(self.scheduler, "running", False):
            self.scheduler.reschedule_job(
                "vk_stories", trigger="interval", minutes=effective_interval
            )

        logger.info(
            "VK-настройки применены: токен %s, интервал %d мин",
            "задан" if effective_token else "не задан",
            effective_interval,
        )

    # ---------- Запуск / остановка ----------

    def start(self):
        self.scheduler.add_job(
            self.check_vk_stories,
            "interval",
            minutes=self._vk_interval,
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
            self._vk_interval,
            Config.TIKTOK_MONITOR_INTERVAL,
        )

    def stop(self):
        self.scheduler.shutdown(wait=False)

    # ---------- Проверка историй и профиля ВК ----------

    @staticmethod
    def _is_owner(tg_user_id: int) -> bool:
        """VK access is owner-only; BOT_OWNER_ID=0 fails closed."""
        owner_id = int(Config.BOT_OWNER_ID or 0)
        return owner_id > 0 and int(tg_user_id) == owner_id

    def _has_vk_token(self) -> bool:
        return bool((getattr(self.vk_client, "token", "") or "").strip())

    def _lock_for(self, tg_user_id: int, tracked_id: int) -> asyncio.Lock:
        """One lock per tracked subscription: serializes check+delivery."""
        key = (int(tg_user_id), int(tracked_id))
        lock = self._check_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._check_locks[key] = lock
        return lock

    async def check_vk_stories(self):
        """Проверить новые истории ВК у всех подписчиков бота."""
        if not self._has_vk_token():
            logger.debug("Проверка ВК пропущена: токен не задан")
            return
        try:
            users = await self.db.get_all_users()
            for user in users:
                tg_user_id = user["id"]
                if not self._is_owner(tg_user_id):
                    continue
                tracked = await self.db.get_tracked_users(tg_user_id)
                for item in tracked:
                    try:
                        await self._check_vk_for_user(tg_user_id, item)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Ошибка проверки ВК для %s: %s",
                            item.get("vk_username") or item.get("vk_user_id"),
                            type(exc).__name__,
                        )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Ошибка в цикле проверки ВК: %s", exc)

    async def _check_vk_for_user(self, tg_user_id: int, tracked: dict):
        if not self._is_owner(tg_user_id):
            return
        if tracked.get("tg_user_id") not in (None, tg_user_id):
            return
        if not self._has_vk_token():
            return

        tracked_id = tracked.get("id", 0)
        async with self._lock_for(tg_user_id, tracked_id):
            vk_user_id = tracked["vk_user_id"]
            username = tracked["vk_username"] or str(vk_user_id)

            # Profile and wall failures must not block story delivery.
            try:
                await self._check_vk_profile(
                    tg_user_id, tracked, vk_user_id, username
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Ошибка проверки профиля ВК %s: %s", username, type(exc).__name__
                )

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

            try:
                await check_vk_posts(
                    self.bot, self.db, self.vk_client, tg_user_id, tracked
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Ошибка проверки стены ВК %s: %s", username, type(exc).__name__
                )

    async def _check_vk_profile(
        self, tg_user_id: int, tracked: dict, vk_user_id: int, username: str
    ):
        """Track safe profile fields; baseline is silent, changes are sent."""
        tracked_id = tracked.get("id")
        if not tracked_id:
            # Without the tracked row id there is no per-subscription key to
            # persist a baseline against; skip rather than collide on 0.
            return
        profile = await asyncio.to_thread(self.vk_client.get_user_profile, vk_user_id)
        if profile is None:
            # Failed or incomplete request: keep the previous baseline.
            return

        # Only the safe field set is ever considered.
        profile = {
            key: profile[key]
            for key in PROFILE_FIELDS
            if key in profile and isinstance(profile[key], str)
        }
        if not profile:
            return

        snapshot = await self.db.get_vk_profile_snapshot(tg_user_id, vk_user_id)
        if snapshot is None:
            await self._save_profile_snapshot(tg_user_id, tracked, vk_user_id, profile, [])
            return

        previous = snapshot["fields"]
        hidden_before = set(snapshot.get("hidden") or [])

        # Fields the API stopped returning may be hidden by privacy, not
        # removed. Keep their last known value but suppress any notification
        # when they become visible again, so hidden data is never disclosed.
        missing = [key for key in previous if key not in profile]
        reappeared = {key for key in profile if key in hidden_before}
        hidden_after = (hidden_before - set(profile)) | set(missing)

        comparable = {key: value for key, value in profile.items() if key not in reappeared}
        lines = self._profile_change_lines(previous, comparable)
        merged = {**previous, **profile}
        if not lines:
            await self._save_profile_snapshot(
                tg_user_id, tracked, vk_user_id, merged, sorted(hidden_after)
            )
            return

        text = (
            f"👤 <b>Изменения профиля</b> — {html.escape(str(username))}\n"
            + "\n".join(lines)
        )
        try:
            await self.bot.send_message(chat_id=tg_user_id, text=text)
        except Exception as exc:  # noqa: BLE001
            # Do not advance the baseline: retry on the next cycle.
            logger.warning(
                "Не удалось отправить изменения профиля ВК %s: %s",
                username, type(exc).__name__,
            )
            return

        await self._save_profile_snapshot(
            tg_user_id, tracked, vk_user_id, merged, sorted(hidden_after)
        )

    async def _save_profile_snapshot(
        self,
        tg_user_id: int,
        tracked: dict,
        vk_user_id: int,
        profile: dict,
        hidden: list[str],
    ):
        await self.db.set_vk_profile_snapshot(
            tracked.get("id", 0), tg_user_id, vk_user_id, profile, hidden
        )

    @staticmethod
    def _profile_change_lines(previous: dict, current: dict) -> list[str]:
        """Human-readable changes for fields present in the new snapshot.

        Only fields already present in the previous baseline can produce a
        notice: a field appearing for the first time may have been hidden by
        privacy rather than edited, so it is recorded silently. Fields
        omitted by the API are not in ``current`` and are never reported as
        removed. A present empty string is a real clear.
        """
        lines: list[str] = []
        for key in PROFILE_FIELDS:
            if key not in current:
                continue
            old = previous.get(key)
            new = current[key]
            if old is None or old == new:
                continue
            label = PROFILE_LABELS.get(key, key)
            if not new:
                lines.append(f"• {label}: удалено (было: {html.escape(str(old))})")
            else:
                lines.append(
                    f"• {label}: {html.escape(str(old))} → {html.escape(str(new))}"
                )
        return lines

    def _story_audience_label(self, story: dict) -> str:
        """Only trust an explicit, authoritative audience value."""
        value = story.get("audience")
        if isinstance(value, str):
            return AUDIENCE_LABELS.get(value, UNKNOWN_AUDIENCE_LABEL)
        return UNKNOWN_AUDIENCE_LABEL

    async def _send_vk_story(self, tg_user_id: int, username: str, story: dict) -> bool:
        """Отправить историю ВК. True — доставлено (файлом/фото/ссылкой).

        Отметка «просмотрено» делается вызывающим кодом только если
        сюда вернулось True.
        """
        async with self._semaphore:
            media_url = story.get("media_url") or ""
            safe_username = html.escape(str(username))
            audience = self._story_audience_label(story)
            views = html.escape(str(story.get("replies", 0)))
            caption = (
                f"📸 <b>Новая история</b> — {safe_username}\n"
                f"🕐 {format_dt(story.get('date'))}\n"
                f"👀 Просмотров: {views}\n"
                f"🔒 Аудитория: {audience}"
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
