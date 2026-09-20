"""Кодирование значений для callback_data (Telegram ограничивает 64 байта)."""
import base64
import urllib.parse


def encode_callback(value: str) -> str:
    """Закодировать строку для безопасного использования в callback_data."""
    return urllib.parse.quote(value, safe="")


def decode_callback(value: str) -> str:
    """Декодировать строку из callback_data."""
    return urllib.parse.unquote(value)


def encode_base64(value: str) -> str:
    """Кодирование в base64url без '=' (для совместимости)."""
    return base64.urlsafe_b64encode(value.encode("utf-8")).rstrip(b"=").decode("ascii")


def decode_base64(value: str) -> str:
    """Декодирование из base64url."""
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding).decode("utf-8")