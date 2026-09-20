"""Скачивание медиа (фото/видео) для отправки в Telegram."""
import logging
import shutil
import uuid
from pathlib import Path
from typing import Optional

import requests

from core.config import Config

logger = logging.getLogger(__name__)

# Лимит Telegram для отправки файлов (с запасом)
MAX_FILE_SIZE = 45 * 1024 * 1024
CHUNK_SIZE = 1024 * 256

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp")
VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v", ".avi")


class MediaDownloader:
    """Скачивает фото/видео по URL во временную папку."""

    def __init__(self, media_dir: Optional[Path] = None):
        self.media_dir = media_dir or Config.MEDIA_DIR
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def download(self, url: str) -> Optional[Path]:
        """Скачать файл по URL. Возвращает путь или None при неудаче."""
        if not url:
            return None
        try:
            resp = requests.get(url, timeout=30, stream=True,
                                headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()

            content_type = resp.headers.get("Content-Type", "")
            extension = self._guess_extension(url, content_type)
            file_path = self.media_dir / f"{uuid.uuid4().hex}{extension}"

            size = 0
            with open(file_path, "wb") as fh:
                for chunk in resp.iter_content(CHUNK_SIZE):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > MAX_FILE_SIZE:
                        fh.close()
                        file_path.unlink(missing_ok=True)
                        logger.warning("Файл слишком большой (%d байт), пропуск", size)
                        return None
                    fh.write(chunk)

            if size == 0:
                file_path.unlink(missing_ok=True)
                return None
            return file_path
        except Exception as exc:  # noqa: BLE001
            logger.debug("Не удалось скачать %s: %s", url, exc)
            return None

    def cleanup(self, file_path: Path):
        """Удалить временный файл."""
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _guess_extension(url: str, content_type: str) -> str:
        path = url.split("?")[0].lower()
        for ext in IMAGE_EXTENSIONS + VIDEO_EXTENSIONS:
            if path.endswith(ext):
                return ext
        if "image" in content_type:
            return ".jpg"
        if "video" in content_type:
            return ".mp4"
        return ".bin"


def copy_media_to(media_dir: Path, source_dir: Path) -> None:
    """Обновить папку с медиа (вспомогательная функция)."""
    shutil.rmtree(media_dir, ignore_errors=True)
    if source_dir.exists():
        shutil.copytree(source_dir, media_dir)