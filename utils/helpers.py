"""Вспомогательные функции."""
import re
from datetime import datetime
from typing import Optional


def sanitize_username(value: str) -> str:
    """Очистить никнейм от символов @ и пробелов."""
    return value.strip().lstrip("@").strip().lower()


def is_valid_vk_input(value: str) -> bool:
    """Проверить, что ввод похож на ID или никнейм ВК."""
    value = value.strip()
    if not value:
        return False
    # Числовой ID или короткое имя (буквы, цифры, подчёркивание)
    return bool(re.fullmatch(r"[A-Za-z0-9_.\-]+", value.lstrip("@")))


def format_dt(timestamp: Optional[int]) -> str:
    """Timestamp -> 'YYYY-MM-DD HH:MM'."""
    if not timestamp:
        return "—"
    try:
        return datetime.fromtimestamp(int(timestamp)).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError):
        return "—"


def error_text(exc: Exception) -> str:
    """Короткое описание ошибки для пользователя."""
    message = str(exc) or exc.__class__.__name__
    return message[:200]