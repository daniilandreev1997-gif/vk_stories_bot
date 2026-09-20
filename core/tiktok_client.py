"""Клиент для получения записей TikTok.

Использует две стратегии получения данных:
1. yt-dlp (рекомендуется) — стабильный доступ к метаданным и видео;
2. Веб-парсинг HTML профиля (fallback) — извлечение JSON из
   __UNIVERSAL_DATA_FOR_REHYDRATION__.

Обе стратегии не требуют официального API-ключа TikTok.
"""
import json
import logging
import re
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Регулярка для извлечения JSON-блока с данными профиля
DATA_RE = re.compile(r"<script[^>]*id=\"__UNIVERSAL_DATA_FOR_REHYDRATION__\"[^>]*>(.*?)</script>", re.S)


class TikTokClient:
    """Клиент для работы с TikTok."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self._ytdlp = None

    # ---------- Внутренние помощники ----------

    def _get_ytdlp(self):
        """Ленивая загрузка yt-dlp (если установлен)."""
        if self._ytdlp is None:
            try:
                import yt_dlp  # noqa: WPS433

                self._ytdlp = yt_dlp
            except ImportError:
                self._ytdlp = False
        return self._ytdlp or None

    @staticmethod
    def _clean_extractor_data(entry: dict) -> Optional[dict]:
        """Преобразование записи из yt-dlp в унифицированный формат."""
        video_id = entry.get("id")
        if not video_id:
            return None
        return {
            "id": str(video_id),
            "desc": entry.get("title") or entry.get("description") or "",
            "video_url": entry.get("url") or "",
            "cover_url": (entry.get("thumbnails") or [{}])[-1].get("url", "")
            if entry.get("thumbnails") else "",
            "is_video": True,
            "create_time": entry.get("timestamp"),
        }

    # ---------- Получение записей пользователя ----------

    def get_user_videos(self, username: str, limit: int = 20) -> list[dict]:
        """Получить последние записи пользователя TikTok.

        Возвращает список словарей: {id, desc, video_url, cover_url, is_video, create_time}.
        """
        username = username.strip().lstrip("@")
        if not username:
            return []

        # Стратегия 1: yt-dlp
        videos = self._get_via_ytdlp(username, limit)
        if videos:
            logger.info("TikTok %s: получено %d записей через yt-dlp", username, len(videos))
            return videos

        # Стратегия 2: веб-парсинг
        videos = self._get_via_html(username, limit)
        if videos:
            logger.info("TikTok %s: получено %d записей через парсинг HTML", username, len(videos))
            return videos

        logger.warning("TikTok %s: не удалось получить записи", username)
        return []

    def _get_via_ytdlp(self, username: str, limit: int) -> list[dict]:
        ytdlp = self._get_ytdlp()
        if not ytdlp:
            return []

        profile_url = f"https://www.tiktok.com/@{username}"
        options = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "playlist_items": f"1-{limit}",
            "socket_timeout": 15,
        }
        try:
            with ytdlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(profile_url, download=False)
            entries = info.get("entries") or []
            videos = [v for v in (self._clean_extractor_data(e) for e in entries) if v]
            # Новые сверху — сортируем по времени публикации
            videos.sort(key=lambda v: v.get("create_time") or 0, reverse=True)
            return videos[:limit]
        except Exception as exc:  # noqa: BLE001
            logger.debug("yt-dlp не сработал для %s: %s", username, exc)
            return []

    def _get_via_html(self, username: str, limit: int) -> list[dict]:
        """Парсинг HTML-страницы профиля TikTok."""
        profile_url = f"https://www.tiktok.com/@{username}"
        try:
            resp = self.session.get(profile_url, timeout=20)
            if resp.status_code != 200:
                logger.debug("HTML-ответ %d для %s", resp.status_code, username)
                return []

            soup = BeautifulSoup(resp.text, "html.parser")
            match = DATA_RE.search(resp.text)
            if not match:
                return []

            data = json.loads(match.group(1))
            user_data = (
                data.get("__DEFAULT_SCOPE__", {})
                .get("webapp.user-detail", {})
                .get("userInfo", {})
            )
            # Актуальная структура TikTok — itemList (post.items остался
            # от старой версии). Оба варианта поддержаны.
            posts = (
                user_data.get("post", {}).get("items", [])
                or user_data.get("itemList", [])
                or []
            )

            videos = []
            for item in posts[:limit]:
                video_id = item.get("id")
                if not video_id:
                    continue
                video = item.get("video", {}) or {}
                # Изображения (photo mode) хранятся в imagePost
                image_post = item.get("imagePost", {}) or {}
                images = image_post.get("images", []) or []
                videos.append({
                    "id": str(video_id),
                    "desc": item.get("desc", ""),
                    "video_url": video.get("playAddr", ""),
                    "cover_url": video.get("cover", ""),
                    "images": [img.get("imageURL", {}).get("urlList", [""])[0] for img in images],
                    "is_video": bool(video.get("playAddr")) and not images,
                    "create_time": item.get("createTime"),
                })
            videos.sort(key=lambda v: v.get("create_time") or 0, reverse=True)
            return videos[:limit]
        except Exception as exc:  # noqa: BLE001
            logger.debug("HTML-парсинг не сработал для %s: %s", username, exc)
            return []

    # ---------- Детали отдельной записи ----------

    def get_post_detail(self, username: str, video_id: str) -> Optional[dict]:
        """Получить детали записи через HTML страницы ролика.

        Плоский листинг (yt-dlp) не различает видео и фото-посты: и те,
        и другие выглядят как страницы роликов. Страница ролика (параметр
        webapp.video-detail) отдаёт точный тип: у фото-поста заполнен
        imagePost.images[].imageURL.urlList, у видео — video.playAddr.

        Возвращает унифицированный dict или None, если страница недоступна
        (бот-защита / капча).
        """
        username = username.strip().lstrip("@")
        url = f"https://www.tiktok.com/@{username}/video/{video_id}"
        try:
            resp = self.session.get(url, timeout=20)
            if resp.status_code != 200:
                logger.debug("Детали TikTok %s (%s): HTTP %d", username, video_id, resp.status_code)
                return None
            match = DATA_RE.search(resp.text)
            if not match:
                logger.debug("Детали TikTok %s (%s): нет данных в HTML", username, video_id)
                return None

            data = json.loads(match.group(1))
            item = (
                data.get("__DEFAULT_SCOPE__", {})
                .get("webapp.video-detail", {})
                .get("itemInfo", {})
                .get("itemStruct", {})
            )
            if not item:
                return None

            images = []
            for img in (item.get("imagePost") or {}).get("images", []) or []:
                url_list = (img.get("imageURL") or {}).get("urlList") or []
                if url_list:
                    images.append(url_list[0])

            video = item.get("video") or {}
            return {
                "id": str(item.get("id") or video_id),
                "desc": item.get("desc", ""),
                "is_video": not images,
                "video_url": video.get("playAddr", "") or "",
                "cover_url": video.get("cover", "") or "",
                "images": images,
                "create_time": item.get("createTime"),
            }
        except Exception as exc:  # noqa: BLE001
            logger.debug("Не удалось получить детали TikTok %s (%s): %s", username, video_id, exc)
            return None

    # ---------- Скачивание видео ----------

    def download_video(self, username: str, video_id: str):
        """Скачать видео TikTok в MEDIA_DIR через yt-dlp.

        Возвращает путь к файлу (с размером > 0) или None.
        При неудаче причина записывается в лог (WARNING), чтобы
        было видно, почему видео не ушло в Telegram.
        """
        ytdlp = self._get_ytdlp()
        if not ytdlp:
            logger.warning("yt-dlp не установлен — скачивание видео TikTok недоступно")
            return None

        from core.config import Config

        media_dir = Config.MEDIA_DIR
        media_dir.mkdir(parents=True, exist_ok=True)
        username = username.strip().lstrip("@")
        safe_name = re.sub(r"[^\w\-]", "_", username)[:40]
        outtmpl = str(media_dir / f"{safe_name}_{video_id[:24]}.%(ext)s")

        options = {
            "quiet": True,
            "no_warnings": True,
            "outtmpl": outtmpl,
            # Видео+аудио через склейку (ffmpeg), иначе цельный файл в любом
            # расширении. Отдельные аудио-форматы не берём.
            "format": "bv*+ba/b",
            "merge_output_format": "mp4",
            "socket_timeout": 20,
            "retries": 3,
            "fragment_retries": 3,
            "noplaylist": True,
            "http_headers": {"User-Agent": USER_AGENT},
            # Защита от бесконечного скачивания файлов больше лимита Telegram
            "max_filesize": 49 * 1024 * 1024,
        }
        ffmpeg_dir = self._find_ffmpeg_dir()
        if ffmpeg_dir:
            options["ffmpeg_location"] = ffmpeg_dir
        video_url = f"https://www.tiktok.com/@{username}/video/{video_id}"
        try:
            with ytdlp.YoutubeDL(options) as ydl:
                ydl.extract_info(video_url, download=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось скачать видео TikTok %s (id=%s): %s", username, video_id, exc)
            return None

        # Найти скачанный файл: не пустой и не аудио-only
        candidates = [
            p for p in media_dir.glob(f"{safe_name}_{video_id[:24]}.*")
            if p.is_file() and p.stat().st_size > 0
        ]
        for candidate in candidates:
            if self._looks_like_video(candidate):
                return candidate
            logger.warning(
                "TikTok %s (id=%s): получен не видеофайл (%s) — пропуск",
                username, video_id, candidate.suffix or candidate.name,
            )
            candidate.unlink(missing_ok=True)
        logger.warning("Скачивание TikTok %s (id=%s) не дало видеофайла на диске", username, video_id)
        return None

    @staticmethod
    def _find_ffmpeg_dir() -> Optional[str]:
        """Найти каталог с ffmpeg (для склейки видео+аудио)."""
        import shutil

        exe = shutil.which("ffmpeg")
        if exe:
            return str(Path(exe).resolve().parent)
        # Известные расположения на машине владельца бота
        candidates = [
            r"C:\Users\danii\ffmpeg\ffmpeg-n8.1-latest-win64-gpl-8.1\bin",
        ]
        for d in candidates:
            if Path(d).joinpath("ffmpeg.exe").exists():
                return d
        return None

    @staticmethod
    def _looks_like_video(path: Path) -> bool:
        """Проверить, что файл действительно видео, а не аудио/мусор."""
        try:
            with open(path, "rb") as fh:
                head = fh.read(16)
        except OSError:
            return False
        if not head:
            return False
        # MP4/MOV: box 'ftyp' в начале (первые 4 байта — размер, следующие 4 — 'ftyp')
        if head[4:8] == b"ftyp":
            brand = head[8:12]
            # Аудио-брэнды M4A/M4B/3gp — это не видео
            return brand not in (b"M4A ", b"M4B ", b"3gp4", b"M4P ")
        # WebM/Matroska
        if head[:4] == b"\x1aE\xdf\xa3":
            return True
        # AVI
        if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
            return True
        return False

    # ---------- Проверка существования пользователя ----------

    def user_exists(self, username: str) -> bool:
        """Проверить, существует ли пользователь TikTok."""
        username = username.strip().lstrip("@")
        videos = self.get_user_videos(username, limit=1)
        return bool(videos)