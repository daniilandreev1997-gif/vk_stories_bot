"""Конфигурация бота: чтение переменных окружения."""
import os
from pathlib import Path

from dotenv import load_dotenv

# Загрузка .env из корня проекта
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _env_int(name: str, default: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name) or default)
    except ValueError:
        return default
    return value if 0 < value <= maximum else default


class Config:
    """Все настройки бота."""

    # Корень проекта (путь к папке, где лежит main.py)
    BASE_DIR: Path = BASE_DIR

    # Telegram
    TG_BOT_TOKEN: str = os.getenv("BOT_TOKEN", "") or os.getenv("TG_BOT_TOKEN", "")
    BOT_OWNER_ID: int = _env_int("BOT_OWNER_ID", 0, (1 << 52) - 1)

    # VK
    VK_API_TOKEN: str = os.getenv("VK_API_TOKEN", "")
    VK_MONITOR_INTERVAL: int = _env_int("VK_MONITOR_INTERVAL_MINUTES", 15, 1440)

    # TikTok
    TIKTOK_MONITOR_INTERVAL: int = _env_int("TIKTOK_MONITOR_INTERVAL_MINUTES", 20, 1440)

    # Общее
    BOT_NAME: str = os.getenv("BOT_NAME", "VKStoriesBot")
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

    # База данных
    _db_path = os.getenv("DB_PATH") or os.getenv("DATABASE_PATH")
    DATA_DIR: Path = Path(os.getenv("DATA_DIR") or (Path(_db_path).parent if _db_path else BASE_DIR / "database"))
    DB_PATH: Path = Path(_db_path) if _db_path else DATA_DIR / "bot.db"

    # Директория для временных файлов (скачанные медиа)
    MEDIA_DIR: Path = DATA_DIR / "media"
    LOG_DIR: Path = DATA_DIR / "logs"

    @classmethod
    def validate(cls) -> list[str]:
        """Проверка обязательных настроек. Возвращает список ошибок."""
        errors = []
        if not cls.TG_BOT_TOKEN:
            errors.append("BOT_TOKEN не задан — установите переменную окружения BOT_TOKEN")
        return errors
