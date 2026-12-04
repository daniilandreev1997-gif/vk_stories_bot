"""Настройка логирования."""
import logging
from logging.handlers import RotatingFileHandler
import sys

# Windows-консоль по умолчанию использует cp1251 — переключаем на UTF-8,
# чтобы кириллица в логах не превращалась в кракозябры
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (ValueError, OSError):
        pass

from core.config import Config


def setup_logger(name: str = "vk_stories_bot") -> logging.Logger:
    """Создать и настроить логгер."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    # UTF-8 для файлового лога на Windows
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

    level = getattr(logging, Config.LOG_LEVEL.upper(), logging.INFO)
    logger.setLevel(level)

    # Логи библиотек (aiogram, apscheduler, httpx) — на уровень ниже, чтобы
    # в bot.log было видно старт поллинга, переподключения и ошибки сети
    for lib_name in ("aiogram", "apscheduler", "httpx", "urllib3", "aiohttp"):
        lib_logger = logging.getLogger(lib_name)
        lib_logger.setLevel(logging.INFO if lib_name == "aiogram" else logging.WARNING)

    formatter = logging.Formatter(
        "[%(asctime)s] %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    logger.addHandler(console)

    # Файловый лог
    file_handler = None
    try:
        log_dir = Config.LOG_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_dir / "bot.log", maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError as exc:
        logger.warning("File logging unavailable: %s", exc)

    # Хэндлеры на корневом логгере — чтобы логи aiogram/httpx тоже попадали
    # в консоль и bot.log (например, старт поллинга и ошибки сети)
    root_logger = logging.getLogger()
    if not any(isinstance(h, logging.FileHandler) for h in root_logger.handlers):
        root_logger.setLevel(logging.INFO)
        root_logger.addHandler(console)
        if file_handler is not None:
            root_logger.addHandler(file_handler)
    # Без дублирования нашего логгера
    logger.propagate = False

    return logger
