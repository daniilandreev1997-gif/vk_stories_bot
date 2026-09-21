"""Конфигурация бота: чтение переменных окружения."""
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

from dotenv import load_dotenv

# Загрузка .env из корня проекта
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


class Config:
    """Все настройки бота."""

    # Корень проекта (путь к папке, где лежит main.py)
    BASE_DIR: Path = BASE_DIR

    # Telegram
    TG_BOT_TOKEN: str = os.getenv("BOT_TOKEN", "") or os.getenv("TG_BOT_TOKEN", "")
    BOT_OWNER_ID: int = int(os.getenv("BOT_OWNER_ID", "0"))

    # VK
    VK_API_TOKEN: str = os.getenv("VK_API_TOKEN", "")
    VK_MONITOR_INTERVAL: int = int(os.getenv("VK_MONITOR_INTERVAL_MINUTES", "15"))

    # TikTok
    TIKTOK_MONITOR_INTERVAL: int = int(os.getenv("TIKTOK_MONITOR_INTERVAL_MINUTES", "20"))

    # Общее
    BOT_NAME: str = os.getenv("BOT_NAME", "VKStoriesBot")
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

    # База данных
    DB_PATH: Path = BASE_DIR / "database" / "bot.db"

    # Директория для временных файлов (скачанные медиа)
    MEDIA_DIR: Path = BASE_DIR / "database" / "media"

    @classmethod
    def validate(cls) -> list[str]:
        """Проверка обязательных настроек. Возвращает список ошибок."""
        errors = []
        if not cls.TG_BOT_TOKEN:
            errors.append("BOT_TOKEN не задан — установите переменную окружения BOT_TOKEN")
        if not cls.VK_API_TOKEN:
            logger.warning("VK_API_TOKEN не задан — мониторинг историй ВК будет недоступен")
        return errors