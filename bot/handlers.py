"""Обработчики команд и callback-кнопок."""
import html
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot.keyboards import (
    get_main_menu_keyboard,
    get_settings_back_keyboard,
    get_settings_keyboard,
    get_tiktok_list_keyboard,
    get_tiktok_menu_keyboard,
    get_vk_list_keyboard,
    get_vk_menu_keyboard,
)
from bot.states import AddUserStates, SettingsStates
from core.config import Config
from core.database import Database
from core.monitor import StoriesMonitor
from core.tiktok_client import TikTokClient
from core.vk_client import VKClient
from utils.encoding import decode_base64, encode_base64
from utils.helpers import error_text, is_valid_vk_input, sanitize_username

logger = logging.getLogger(__name__)

router = Router()

# Зависимости (наполняются в main.py)
db: Database = None
monitor: StoriesMonitor = None
vk_client: VKClient = None
tiktok_client: TikTokClient = None


def setup_deps(database: Database, stories_monitor: StoriesMonitor):
    """Внедрение зависимостей."""
    global db, monitor, vk_client, tiktok_client  # noqa: PLW0603
    db = database
    monitor = stories_monitor
    vk_client = stories_monitor.vk_client
    tiktok_client = stories_monitor.tiktok_client


# ============================================================
# Settings: access control and validation
# ============================================================

MIN_VK_INTERVAL_MINUTES = 1
MAX_VK_INTERVAL_MINUTES = 1440

DENIED_SETTINGS_TEXT = (
    "⛔ Настройки доступны только владельцу бота в личном чате."
)
DENIED_VK_API_TEXT = (
    "⛔ Операции с VK доступны только владельцу бота в личном чате."
)
NO_VK_TOKEN_TEXT = (
    "🔑 VK-токен не задан. Владелец может добавить его в "
    "«⚙️ Настройки» → «🔑 VK-токен»."
)


def _can_edit_settings(user_id: int, chat_type: str | None) -> bool:
    """Owner-only settings: private chat AND configured BOT_OWNER_ID.

    BOT_OWNER_ID == 0 (or negative) fails closed so an unconfigured bot
    never exposes settings editing to everyone.
    """
    owner_id = int(Config.BOT_OWNER_ID or 0)
    if owner_id <= 0:
        return False
    if chat_type != "private":
        return False
    return int(user_id) == owner_id


def _can_run_vk_api(user_id: int, chat_type: str | None) -> bool:
    """VK API-triggering actions share the owner-only/private-chat rule."""
    return _can_edit_settings(user_id, chat_type)


def _message_chat_type(message: Message) -> str | None:
    chat = getattr(message, "chat", None)
    return getattr(chat, "type", None) if chat else None


def _can_edit_settings_for_message(message: Message) -> bool:
    return _can_edit_settings(message.from_user.id, _message_chat_type(message))


def _can_edit_settings_for_callback(callback: CallbackQuery) -> bool:
    message = getattr(callback, "message", None)
    chat = getattr(message, "chat", None) if message else None
    chat_type = getattr(chat, "type", None) if chat else None
    return _can_edit_settings(callback.from_user.id, chat_type)


def _can_run_vk_api_for_message(message: Message) -> bool:
    return _can_run_vk_api(message.from_user.id, _message_chat_type(message))


def _can_run_vk_api_for_callback(callback: CallbackQuery) -> bool:
    message = getattr(callback, "message", None)
    chat = getattr(message, "chat", None) if message else None
    chat_type = getattr(chat, "type", None) if chat else None
    return _can_run_vk_api(callback.from_user.id, chat_type)


def _esc(value) -> str:
    """HTML-escape a display value from VK/DB before it reaches a message."""
    return html.escape(str(value), quote=False)


def _live_vk_client():
    """Return the monitor's current VK client, else the module-level one."""
    if monitor is not None:
        for attr in ("vk_client", "vk"):
            client = getattr(monitor, attr, None)
            if client is not None:
                return client
    return vk_client


def _effective_vk_token() -> str:
    """Return the effective token kept on the live client (Config fallback)."""
    client = _live_vk_client()
    for value in (getattr(client, "token", None) if client else None, Config.VK_API_TOKEN):
        if value and str(value).strip():
            return str(value).strip()
    return ""


def _has_vk_token() -> bool:
    return bool(_effective_vk_token())


async def _ack_callback(
    callback: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    """Acknowledge a callback without aborting on expiry."""
    try:
        await callback.answer(text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        detail = exc.message.casefold()
        if "query is too old" not in detail and "query id is invalid" not in detail:
            raise
        logger.debug("Telegram callback expired before acknowledgement")


def _parse_interval_minutes(raw: str | None) -> int | None:
    """Parse interval minutes; only integers in 1..1440 are accepted."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if MIN_VK_INTERVAL_MINUTES <= value <= MAX_VK_INTERVAL_MINUTES:
        return value
    return None


def _looks_like_vk_token(token: str) -> bool:
    """Reject empty or whitespace-containing token input."""
    value = (token or "").strip()
    if not value:
        return False
    return not any(char.isspace() for char in value)


# ============================================================
# Общие команды
# ============================================================

@router.message(CommandStart())
async def cmd_start(message: Message):
    """Команда /start."""
    await db.upsert_user(message.from_user.id, message.from_user.username)
    await message.answer(
        "👋 <b>Добро пожаловать!</b>\n\n"
        "Я мониторю <b>активности ВКонтакте</b> 📸 и новые записи <b>TikTok</b> 🎵\n\n"
        "📖 <b>Как это работает:</b>\n"
        "• Добавьте пользователя — я пришлю доступные истории и записи\n"
        "• Дальше буду присылать только <b>новые</b> каждые 10–20 минут\n\n"
        "Команды:\n"
        "<code>/add</code> — добавить ВК пользователя\n"
        "<code>/add_tiktok</code> — добавить TikTok пользователя\n"
        "<code>/list</code> — список отслеживаемых\n"
        "<code>/status</code> — статус бота\n"
        "<code>/settings</code> — настройки VK (владелец)\n"
        "<code>/help</code> — подробная помощь",
        reply_markup=get_main_menu_keyboard(),
    )


@router.message(Command("help"))
async def cmd_help(message: Message):
    """Команда /help."""
    await db.upsert_user(message.from_user.id, message.from_user.username)
    await message.answer(
        "❓ <b>Помощь</b>\n\n"
        "<b>📸 Мониторинг ВК</b>\n"
        "<code>/add</code> — добавить пользователя (ID или ник)\n"
        "<code>/remove</code> — удалить пользователя\n"
        "<code>/list</code> — список отслеживаемых\n"
        "<code>/clear</code> — очистить список\n"
        "<code>/sync_vk</code> — проверить активности ВК прямо сейчас\n\n"
        "<b>🎵 Мониторинг TikTok</b>\n"
        "<code>/add_tiktok &lt;ник&gt;</code> — добавить пользователя\n"
        "<code>/remove_tiktok</code> — удалить пользователя\n"
        "<code>/list_tiktok</code> — список отслеживаемых\n"
        "<code>/clear_tiktok</code> — очистить список\n"
        "<code>/sync_tiktok</code> — проверка прямо сейчас\n\n"
        "<b>⏱️ Интервалы проверки</b>\n"
        "• Истории и новые записи ВК: по умолчанию каждые 15 минут\n"
        "• Записи TikTok: каждые 20 минут\n"
        "• Владелец может изменить токен и интервал ВК: /settings\n\n"
        "При первом добавлении присылаются <b>все</b> доступные истории и записи,\n"
        "далее — только <b>новые</b>.",
        reply_markup=get_main_menu_keyboard(),
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    """Отмена текущего действия."""
    await state.clear()
    await message.answer("🚫 Действие отменено.", reply_markup=get_main_menu_keyboard())


@router.message(Command("status"))
async def cmd_status(message: Message):
    """Команда /status."""
    await db.upsert_user(message.from_user.id, message.from_user.username)
    vk_users = await db.get_tracked_users(message.from_user.id)
    tt_users = await db.get_tracked_tiktok(message.from_user.id)

    left = right = None

    def fmt_cell(rows, total, label, emoji):
        text = f"{emoji} <b>{label}:</b> {total}\n"
        for r in rows[:5]:
            name = _esc(r.get("vk_username") or r.get("tiktok_username") or "?")
            text += f"• {name}\n"
        if len(rows) > 5:
            text += f"• … и ещё {len(rows) - 5}\n"
        return text

    vk_text = fmt_cell(vk_users, len(vk_users), "ВК", "📸")
    tt_text = fmt_cell(tt_users, len(tt_users), "TikTok", "🎵")
    vk_interval, _ = await _load_settings_view()

    text = (
        "📊 <b>Статус бота</b>\n\n"
        f"{vk_text}\n{tt_text}\n"
        "⚙️ <b>Настройки:</b>\n"
        f"• ВК: каждые {vk_interval} мин\n"
        "• TikTok: каждые 20 мин\n"
        "• Режим: только новые после первого показа"
    )
    await message.answer(text, reply_markup=get_main_menu_keyboard())


# ============================================================
# ВК: добавление
# ============================================================

@router.message(Command("add"))
async def cmd_add(message: Message, state: FSMContext):
    """Команда /add — начало добавления ВК пользователя."""
    if not _can_run_vk_api_for_message(message):
        await message.answer(DENIED_VK_API_TEXT)
        return
    if not _has_vk_token():
        await message.answer(NO_VK_TOKEN_TEXT, reply_markup=get_vk_menu_keyboard())
        return
    await state.set_state(AddUserStates.waiting_vk_id)
    await message.answer(
        "📝 <b>Добавление пользователя ВК</b>\n\n"
        "Введите <b>ID</b> или <b>никнейм</b> пользователя:\n\n"
        "Примеры:\n"
        "<code>durov</code>\n"
        "<code>@durov</code>\n"
        "<code>1</code>\n\n"
        "Отмена: /cancel"
    )


@router.message(AddUserStates.waiting_vk_id)
async def process_vk_user(message: Message, state: FSMContext):
    """Обработка введённого ID/ника ВК."""
    if not _can_run_vk_api_for_message(message):
        await state.clear()
        await message.answer(DENIED_VK_API_TEXT)
        return

    if not _has_vk_token():
        await state.clear()
        await message.answer(NO_VK_TOKEN_TEXT, reply_markup=get_vk_menu_keyboard())
        return

    user_input = (message.text or "").strip().lstrip("@")
    if not is_valid_vk_input(user_input):
        await message.answer("❌ Неверный формат. Введите ID или никнейм (только латиница, цифры, _ - .)")
        return

    await message.answer("⏳ Проверяю пользователя…")

    # Разрешение ника в ID
    if not user_input.isdigit():
        vk_user_id = await _resolve_vk(user_input)
        if vk_user_id is None:
            await message.answer("❌ Пользователь не найден. Проверьте никнейм.")
            return
    else:
        vk_user_id = int(user_input)

    user_info = await _vk_info(vk_user_id)
    if user_info is None:
        await message.answer("❌ Не удалось получить информацию о пользователе.")
        return

    username = user_info.get("screen_name") or user_info.get("domain") or str(vk_user_id)
    display = f"{user_info.get('first_name', '')} {user_info.get('last_name', '')}".strip() or username
    display = _esc(display)

    added = await db.add_tracked_user(message.from_user.id, vk_user_id, username)
    if not added:
        await message.answer(
            f"⚠️ Пользователь <b>{display}</b> уже в списке мониторинга.",
            reply_markup=get_vk_menu_keyboard(),
        )
    else:
        await message.answer(
            f"✅ <b>{display}</b> добавлен в мониторинг!\n\n"
            "Первый сбор историй произойдёт автоматически — "
            "пришлю все доступные истории, дальше только новые.",
            reply_markup=get_vk_menu_keyboard(),
        )
    await state.clear()


async def _resolve_vk(text: str):
    """Resolve a VK nickname to an ID (in a worker thread)."""
    import asyncio

    client = _live_vk_client()
    if client is None:
        return None
    return await asyncio.to_thread(client.resolve_username, text)


async def _vk_info(user_id: int):
    """Fetch VK user info (in a worker thread)."""
    import asyncio

    client = _live_vk_client()
    if client is None:
        return None
    return await asyncio.to_thread(client.get_user_info, user_id)


# ============================================================
# ВК: список / удаление / очистка
# ============================================================

@router.message(Command("list"))
async def cmd_list_vk(message: Message):
    """Команда /list — список отслеживаемых ВК."""
    users = await db.get_tracked_users(message.from_user.id)
    if not users:
        await message.answer(
            "📭 В списке мониторинга ВК пока никого нет.\n\n"
            "Добавьте пользователя: /add",
            reply_markup=get_vk_menu_keyboard(),
        )
        return
    text = "📋 <b>Отслеживаемые пользователи ВК:</b>\n\n"
    for u in users:
        name = _esc(u.get("vk_username") or str(u["vk_user_id"]))
        text += f"• <b>{name}</b> (ID: {u['vk_user_id']})\n"
    await message.answer(text, reply_markup=await get_vk_list_keyboard(db, message.from_user.id))


@router.message(Command("remove"))
async def cmd_remove_vk(message: Message):
    """Команда /remove — выбор пользователя для удаления."""
    users = await db.get_tracked_users(message.from_user.id)
    if not users:
        await message.answer("📭 Список пуст — удалять нечего.", reply_markup=get_vk_menu_keyboard())
        return
    await message.answer(
        "Выберите пользователя для удаления:",
        reply_markup=await get_vk_list_keyboard(db, message.from_user.id),
    )


@router.message(Command("clear"))
async def cmd_clear_vk(message: Message):
    """Команда /clear — очистка списка ВК."""
    await db.clear_tracked_users(message.from_user.id)
    await message.answer("🗑️ Список мониторинга ВК очищен.", reply_markup=get_vk_menu_keyboard())


@router.message(Command("sync_vk"))
async def cmd_sync_vk(message: Message):
    """Команда /sync_vk — проверить активности ВК сейчас."""
    if not _can_run_vk_api_for_message(message):
        await message.answer(DENIED_VK_API_TEXT)
        return
    if not _has_vk_token():
        await message.answer(NO_VK_TOKEN_TEXT, reply_markup=get_vk_menu_keyboard())
        return
    await _run_vk_check(message.from_user.id)
    await message.answer("✅ Проверка ВК завершена.", reply_markup=get_vk_menu_keyboard())


async def _run_vk_check(tg_user_id: int):
    users = await db.get_tracked_users(tg_user_id)
    for item in users:
        await monitor._check_vk_for_user(tg_user_id, item)  # noqa: SLF001


# ============================================================
# TikTok: добавление
# ============================================================

@router.message(Command("add_tiktok"))
async def cmd_add_tiktok(message: Message, state: FSMContext):
    """Команда /add_tiktok."""
    args = message.text.split(maxsplit=1)
    if len(args) == 2:
        # Ник передан сразу — обрабатываем без ожидания ввода
        await _process_tiktok_username(message.from_user.id, args[1])
        return

    await state.set_state(AddUserStates.waiting_tiktok)
    await message.answer(
        "🎵 <b>Добавление пользователя TikTok</b>\n\n"
        "Введите <b>никнейм</b> пользователя:\n\n"
        "Пример: <code>khaby.lame</code>\n\n"
        "Отмена: /cancel"
    )


@router.message(AddUserStates.waiting_tiktok)
async def process_tiktok_user(message: Message, state: FSMContext):
    """Обработка ника TikTok."""
    await _process_tiktok_username(message.from_user.id, message.text)
    await state.clear()


async def _process_tiktok_username(tg_user_id: int, raw: str):
    username = sanitize_username(raw)
    if not username:
        await _safe_answer(tg_user_id, "❌ Пустое имя пользователя.")
        return
    safe_username = _esc(username)

    existed = await db.add_tracked_tiktok(tg_user_id, username)
    if not existed:
        await _safe_answer(
            tg_user_id,
            f"⚠️ Пользователь <b>@{safe_username}</b> уже в списке мониторинга.",
        )
        return

    # Фоновая проверка доступности пользователя. Пользователь НЕ удаляется,
    # даже если сейчас не удалось получить записи: TikTok часто отвечает
    # бот-защитой, и запись, помеченная удалённой, потерялась бы навсегда.
    await _safe_answer(tg_user_id, f"⏳ Проверяю @{safe_username}…")
    ok = await _tt_exists(username)
    if not ok:
        await _safe_answer(
            tg_user_id,
            f"⚠️ Не удалось подтвердить профиль <b>@{safe_username}</b> — "
            "TikTok может временно блокировать запросы (бот-защита).\n"
            "Пользователь оставлен в списке мониторинга; "
            "записи будут приходить, как только доступ восстановится.",
        )
        return

    await _safe_answer(
        tg_user_id,
        f"✅ <b>@{safe_username}</b> добавлен в мониторинг TikTok!\n\n"
        "При первом сборе пришлю последние записи, дальше — только новые.",
    )


async def _tt_exists(username: str) -> bool:
    import asyncio

    return await asyncio.to_thread(tiktok_client.user_exists, username)


async def _safe_answer(tg_user_id: int, text: str):
    from aiogram import Bot

    # Для упрощения — используем bot из монитора
    await monitor.bot.send_message(chat_id=tg_user_id, text=text)


# ============================================================
# TikTok: список / удаление / очистка
# ============================================================

@router.message(Command("list_tiktok"))
async def cmd_list_tiktok(message: Message):
    """Команда /list_tiktok."""
    users = await db.get_tracked_tiktok(message.from_user.id)
    if not users:
        await message.answer(
            "📭 В списке мониторинга TikTok пока никого нет.\n\n"
            "Добавьте пользователя: /add_tiktok",
            reply_markup=get_tiktok_menu_keyboard(),
        )
        return
    text = "📋 <b>Отслеживаемые пользователи TikTok:</b>\n\n"
    for u in users:
        text += f"• <b>@{_esc(u['tiktok_username'])}</b>\n"
    await message.answer(text, reply_markup=await get_tiktok_list_keyboard(db, message.from_user.id))


@router.message(Command("remove_tiktok"))
async def cmd_remove_tiktok(message: Message):
    """Команда /remove_tiktok."""
    users = await db.get_tracked_tiktok(message.from_user.id)
    if not users:
        await message.answer("📭 Список пуст — удалять нечего.", reply_markup=get_tiktok_menu_keyboard())
        return
    await message.answer(
        "Выберите пользователя для удаления:",
        reply_markup=await get_tiktok_list_keyboard(db, message.from_user.id),
    )


@router.message(Command("clear_tiktok"))
async def cmd_clear_tiktok(message: Message):
    """Команда /clear_tiktok."""
    await db.clear_tracked_tiktok(message.from_user.id)
    await message.answer("🗑️ Список мониторинга TikTok очищен.", reply_markup=get_tiktok_menu_keyboard())


@router.message(Command("sync_tiktok"))
async def cmd_sync_tiktok(message: Message):
    """Команда /sync_tiktok — проверка TikTok сейчас."""
    users = await db.get_tracked_tiktok(message.from_user.id)
    for item in users:
        await monitor._check_tiktok_for_user(message.from_user.id, item)  # noqa: SLF001
    await message.answer("✅ Проверка TikTok завершена.", reply_markup=get_tiktok_menu_keyboard())


# ============================================================
# VK settings (owner only, private chat only)
# ============================================================

def _settings_text(interval: int, token_set: bool) -> str:
    token_line = "✅ задан" if token_set else "❌ не задан"
    return (
        "⚙️ <b>Настройки VK</b>\n\n"
        f"🔑 Токен: {token_line}\n"
        f"⏱️ Интервал проверки: каждые <b>{interval}</b> мин\n\n"
        "Изменять настройки может только владелец бота в личном чате."
    )


async def _load_settings_view() -> tuple[int, bool]:
    """Return (interval minutes, token configured) using DB then Config."""
    _, stored_interval = await db.get_vk_settings()
    interval = stored_interval or int(Config.VK_MONITOR_INTERVAL or 15)
    token_set = _has_vk_token()
    return interval, token_set


async def _reload_monitor_settings() -> None:
    """Ask the monitor to apply persisted settings; never log secrets."""
    reloader = getattr(monitor, "reload_vk_settings", None) if monitor else None
    if reloader is None:
        return
    try:
        await reloader()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Не удалось перезагрузить VK-настройки: %s", type(exc).__name__
        )


@router.message(Command("settings"))
async def cmd_settings(message: Message):
    """Command /settings: VK settings menu (owner, private chat only)."""
    if not _can_edit_settings_for_message(message):
        await message.answer(DENIED_SETTINGS_TEXT)
        return
    interval, token_set = await _load_settings_view()
    await message.answer(
        _settings_text(interval, token_set),
        reply_markup=get_settings_keyboard(),
    )


@router.message(SettingsStates.waiting_vk_token)
async def process_vk_token(message: Message, state: FSMContext):
    """Handle a new VK token: delete the message, store it, reload."""
    if not _can_edit_settings_for_message(message):
        await state.clear()
        await message.answer(DENIED_SETTINGS_TEXT)
        return

    raw = (message.text or "").strip()

    # Try to delete the incoming message first so the token is not left
    # in the chat history. Deletion failure must not block the update.
    delete_warning = ""
    try:
        await message.delete()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Не удалось удалить сообщение с токеном: %s", type(exc).__name__)
        delete_warning = "⚠️ Не удалось удалить ваше сообщение. Удалите его вручную.\n\n"

    if not _looks_like_vk_token(raw):
        await state.set_state(SettingsStates.waiting_vk_token)
        await message.answer(
            delete_warning + "❌ Токен пустой или содержит пробелы. Введите токен одной строкой.",
            reply_markup=get_settings_back_keyboard(),
        )
        return

    try:
        await db.set_vk_token(raw)
    except Exception as exc:  # noqa: BLE001
        # Log only the error type: never risk the token reaching a log line.
        logger.error("Не удалось сохранить VK-токен: %s", type(exc).__name__)
        await state.clear()
        await message.answer(
            delete_warning + "❌ Не удалось сохранить токен. Попробуйте позже.",
            reply_markup=get_settings_back_keyboard(),
        )
        return

    await state.clear()
    await _reload_monitor_settings()
    interval, token_set = await _load_settings_view()
    await message.answer(
        delete_warning + "✅ VK-токен сохранён.\n\n" + _settings_text(interval, token_set),
        reply_markup=get_settings_keyboard(),
    )


@router.message(SettingsStates.waiting_vk_interval)
async def process_vk_interval(message: Message, state: FSMContext):
    """Handle a VK check interval: integer minutes in 1..1440."""
    if not _can_edit_settings_for_message(message):
        await state.clear()
        await message.answer(DENIED_SETTINGS_TEXT)
        return

    await state.clear()
    minutes = _parse_interval_minutes(message.text)
    if minutes is None:
        await state.set_state(SettingsStates.waiting_vk_interval)
        await message.answer(
            f"❌ Некорректный интервал. Введите целое число минут от "
            f"{MIN_VK_INTERVAL_MINUTES} до {MAX_VK_INTERVAL_MINUTES}.",
            reply_markup=get_settings_back_keyboard(),
        )
        return

    try:
        await db.set_vk_interval_minutes(minutes)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось сохранить интервал ВК")
        await message.answer(
            "❌ Не удалось сохранить интервал. Попробуйте позже.",
            reply_markup=get_settings_back_keyboard(),
        )
        return

    await _reload_monitor_settings()
    _, token_set = await _load_settings_view()
    await message.answer(
        f"✅ Интервал проверки ВК: каждые <b>{minutes}</b> мин.\n\n"
        + _settings_text(minutes, token_set),
        reply_markup=get_settings_keyboard(),
    )


# ============================================================
# Callback-обработчики
# ============================================================

@router.callback_query(F.data == "back_to_main")
async def cb_back_main(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(
        "👋 <b>Главное меню</b>",
        reply_markup=get_main_menu_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "settings")
async def cb_settings(callback: CallbackQuery, state: FSMContext):
    if not _can_edit_settings_for_callback(callback):
        await callback.answer(DENIED_SETTINGS_TEXT, show_alert=True)
        return
    await state.clear()
    interval, token_set = await _load_settings_view()
    await callback.message.edit_text(
        _settings_text(interval, token_set),
        reply_markup=get_settings_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "settings_token")
async def cb_settings_token(callback: CallbackQuery, state: FSMContext):
    if not _can_edit_settings_for_callback(callback):
        await callback.answer(DENIED_SETTINGS_TEXT, show_alert=True)
        return
    await state.set_state(SettingsStates.waiting_vk_token)
    await callback.message.edit_text(
        "🔑 <b>Новый VK-токен</b>\n\n"
        "Отправьте токен одним сообщением. Бот попробует удалить его "
        "и не будет показывать токен в ответе.\n\n"
        "Отмена: /cancel",
        reply_markup=get_settings_back_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "settings_interval")
async def cb_settings_interval(callback: CallbackQuery, state: FSMContext):
    if not _can_edit_settings_for_callback(callback):
        await callback.answer(DENIED_SETTINGS_TEXT, show_alert=True)
        return
    await state.set_state(SettingsStates.waiting_vk_interval)
    await callback.message.edit_text(
        "⏱️ <b>Интервал проверки ВК</b>\n\n"
        f"Введите целое число минут от {MIN_VK_INTERVAL_MINUTES} "
        f"до {MAX_VK_INTERVAL_MINUTES}.\n\n"
        "Отмена: /cancel",
        reply_markup=get_settings_back_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "menu_vk")
async def cb_menu_vk(callback: CallbackQuery):
    interval, _ = await _load_settings_view()
    await callback.message.edit_text(
        "📸 <b>Мониторинг ВК</b>\n\n"
        "• Добавляйте пользователей ВК — пришлю доступные материалы\n"
        f"• Новые события приходят автоматически каждые {interval} минут",
        reply_markup=get_vk_menu_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "menu_tiktok")
async def cb_menu_tiktok(callback: CallbackQuery):
    await callback.message.edit_text(
        "🎵 <b>Мониторинг TikTok</b>\n\n"
        "• Добавляйте пользователей — пришлю последние записи\n"
        "• Новые записи приходят автоматически каждые 20 минут",
        reply_markup=get_tiktok_menu_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "vk_add")
async def cb_vk_add(callback: CallbackQuery, state: FSMContext):
    if not _can_run_vk_api_for_callback(callback):
        await callback.answer(DENIED_VK_API_TEXT, show_alert=True)
        return
    if not _has_vk_token():
        await callback.answer(NO_VK_TOKEN_TEXT, show_alert=True)
        return
    await state.set_state(AddUserStates.waiting_vk_id)
    await callback.message.edit_text(
        "📝 Введите ID или никнейм пользователя ВК:\n\n"
        "Примеры: <code>durov</code>, <code>1</code>"
    )
    await callback.answer()


@router.callback_query(F.data == "vk_list")
async def cb_vk_list(callback: CallbackQuery):
    users = await db.get_tracked_users(callback.from_user.id)
    if not users:
        text = "📭 В списке мониторинга ВК никого нет."
    else:
        text = "📋 <b>Отслеживаемые ВК:</b>\n\n" + "\n".join(
            f"• <b>{_esc(u.get('vk_username') or u['vk_user_id'])}</b> (ID: {u['vk_user_id']})"
            for u in users
        )
    await callback.message.edit_text(text, reply_markup=await get_vk_list_keyboard(db, callback.from_user.id))
    await callback.answer()


@router.callback_query(F.data == "vk_clear")
async def cb_vk_clear(callback: CallbackQuery):
    await db.clear_tracked_users(callback.from_user.id)
    await callback.message.edit_text("🗑️ Список мониторинга ВК очищен.", reply_markup=get_vk_menu_keyboard())
    await callback.answer()


@router.callback_query(F.data == "vk_sync")
async def cb_vk_sync(callback: CallbackQuery):
    if not _can_run_vk_api_for_callback(callback):
        await _ack_callback(callback, DENIED_VK_API_TEXT, show_alert=True)
        return
    if not _has_vk_token():
        await _ack_callback(callback, NO_VK_TOKEN_TEXT, show_alert=True)
        return
    # Acknowledge before the VK pass, which may outlive the callback query.
    await _ack_callback(callback)
    try:
        await callback.message.edit_text("⏳ Проверяю ВК…")
        await _run_vk_check(callback.from_user.id)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось выполнить проверку ВК по кнопке")
        result = "❌ Не удалось выполнить проверку ВК. Попробуйте позже."
    else:
        result = "✅ Проверка ВК завершена."
    try:
        await callback.message.edit_text(result, reply_markup=get_vk_menu_keyboard())
    except TelegramBadRequest:
        logger.warning("Не удалось обновить сообщение о результате проверки ВК")


@router.callback_query(F.data == "back_to_vk")
async def cb_back_vk(callback: CallbackQuery):
    await cb_menu_vk(callback)


@router.callback_query(F.data.startswith("vk_remove_"))
async def cb_vk_remove(callback: CallbackQuery):
    vk_user_id = int(callback.data.split("_")[2])
    removed = await db.remove_tracked_user(callback.from_user.id, vk_user_id)
    if removed:
        await callback.answer("✅ Пользователь удалён", show_alert=True)
    else:
        await callback.answer("⚠️ Не удалось удалить", show_alert=True)
    users = await db.get_tracked_users(callback.from_user.id)
    text = "📋 Список обновлён:\n" + "\n".join(
        f"• <b>{_esc(u.get('vk_username') or u['vk_user_id'])}</b> (ID: {u['vk_user_id']})" for u in users
    ) if users else "📭 Список мониторинга ВК пуст."
    await callback.message.edit_text(text, reply_markup=await get_vk_list_keyboard(db, callback.from_user.id))


@router.callback_query(F.data == "tt_add")
async def cb_tt_add(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AddUserStates.waiting_tiktok)
    await callback.message.edit_text("🎵 Введите никнейм пользователя TikTok:")
    await callback.answer()


@router.callback_query(F.data == "tt_list")
async def cb_tt_list(callback: CallbackQuery):
    users = await db.get_tracked_tiktok(callback.from_user.id)
    if not users:
        text = "📭 В списке мониторинга TikTok никого нет."
    else:
        text = "📋 <b>Отслеживаемые TikTok:</b>\n\n" + "\n".join(
            f"• <b>@{_esc(u['tiktok_username'])}</b>" for u in users
        )
    await callback.message.edit_text(text, reply_markup=await get_tiktok_list_keyboard(db, callback.from_user.id))
    await callback.answer()


@router.callback_query(F.data == "tt_clear")
async def cb_tt_clear(callback: CallbackQuery):
    await db.clear_tracked_tiktok(callback.from_user.id)
    await callback.message.edit_text("🗑️ Список мониторинга TikTok очищен.", reply_markup=get_tiktok_menu_keyboard())
    await callback.answer()


@router.callback_query(F.data == "tt_sync")
async def cb_tt_sync(callback: CallbackQuery):
    await _ack_callback(callback)
    await callback.message.edit_text("⏳ Проверяю TikTok…")
    users = await db.get_tracked_tiktok(callback.from_user.id)
    for item in users:
        await monitor._check_tiktok_for_user(callback.from_user.id, item)  # noqa: SLF001
    await callback.message.edit_text("✅ Проверка TikTok завершена.", reply_markup=get_tiktok_menu_keyboard())


@router.callback_query(F.data == "back_to_tiktok")
async def cb_back_tiktok(callback: CallbackQuery):
    await cb_menu_tiktok(callback)


@router.callback_query(F.data.startswith("tt_remove_"))
async def cb_tt_remove(callback: CallbackQuery):
    encoded = callback.data[len("tt_remove_"):]
    try:
        username = decode_base64(encoded)
    except Exception:  # noqa: BLE001
        username = encoded
    removed = await db.remove_tracked_tiktok(callback.from_user.id, username)
    if removed:
        await callback.answer("✅ Пользователь удалён", show_alert=True)
    else:
        await callback.answer("⚠️ Не удалось удалить", show_alert=True)
    users = await db.get_tracked_tiktok(callback.from_user.id)
    text = "📋 Список обновлён:\n" + "\n".join(
        f"• <b>@{_esc(u['tiktok_username'])}</b>" for u in users
    ) if users else "📭 Список мониторинга TikTok пуст."
    await callback.message.edit_text(text, reply_markup=await get_tiktok_list_keyboard(db, callback.from_user.id))


@router.callback_query(F.data == "status")
async def cb_status(callback: CallbackQuery):
    await cmd_status(callback.message)
    await callback.answer()


@router.callback_query(F.data == "help")
async def cb_help(callback: CallbackQuery):
    await callback.message.edit_text(
        "❓ <b>Помощь</b>\n\n"
        "📸 <b>ВК:</b> /add, /remove, /list, /clear, /sync_vk\n"
        "🎵 <b>TikTok:</b> /add_tiktok, /remove_tiktok, /list_tiktok, /clear_tiktok, /sync_tiktok\n"
        "⚙️ <b>Общие:</b> /start, /status, /settings, /help, /cancel\n\n"
        "Первый показ — все доступные материалы, далее — только новые.",
        reply_markup=get_main_menu_keyboard(),
    )
    await callback.answer()
