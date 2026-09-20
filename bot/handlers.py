"""Обработчики команд и callback-кнопок."""
import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot.keyboards import (
    get_main_menu_keyboard,
    get_tiktok_list_keyboard,
    get_tiktok_menu_keyboard,
    get_vk_list_keyboard,
    get_vk_menu_keyboard,
)
from bot.states import AddUserStates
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
# Общие команды
# ============================================================

@router.message(CommandStart())
async def cmd_start(message: Message):
    """Команда /start."""
    await db.upsert_user(message.from_user.id, message.from_user.username)
    await message.answer(
        "👋 <b>Добро пожаловать!</b>\n\n"
        "Я мониторю <b>истории ВКонтакте</b> 📸 и новые записи <b>TikTok</b> 🎵\n\n"
        "📖 <b>Как это работает:</b>\n"
        "• Добавьте пользователя — я пришлю все его активные истории/записи\n"
        "• Дальше буду присылать только <b>новые</b> каждые 10–20 минут\n\n"
        "Команды:\n"
        "<code>/add</code> — добавить ВК пользователя\n"
        "<code>/add_tiktok</code> — добавить TikTok пользователя\n"
        "<code>/list</code> — список отслеживаемых\n"
        "<code>/status</code> — статус бота\n"
        "<code>/help</code> — подробная помощь",
        reply_markup=get_main_menu_keyboard(),
    )


@router.message(Command("help"))
async def cmd_help(message: Message):
    """Команда /help."""
    await db.upsert_user(message.from_user.id, message.from_user.username)
    await message.answer(
        "❓ <b>Помощь</b>\n\n"
        "<b>📸 Мониторинг историй ВК</b>\n"
        "<code>/add</code> — добавить пользователя (ID или ник)\n"
        "<code>/remove</code> — удалить пользователя\n"
        "<code>/list</code> — список отслеживаемых\n"
        "<code>/clear</code> — очистить список\n"
        "<code>/sync_vk</code> — проверить истории прямо сейчас\n\n"
        "<b>🎵 Мониторинг TikTok</b>\n"
        "<code>/add_tiktok &lt;ник&gt;</code> — добавить пользователя\n"
        "<code>/remove_tiktok</code> — удалить пользователя\n"
        "<code>/list_tiktok</code> — список отслеживаемых\n"
        "<code>/clear_tiktok</code> — очистить список\n"
        "<code>/sync_tiktok</code> — проверка прямо сейчас\n\n"
        "<b>⏱️ Интервалы проверки</b>\n"
        "• Истории ВК: каждые 15 минут\n"
        "• Записи TikTok: каждые 20 минут\n\n"
        "При первом добавлении присылаются <b>все</b> доступные истории,\n"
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
            name = r.get("vk_username") or r.get("tiktok_username") or "?"
            text += f"• {name}\n"
        if len(rows) > 5:
            text += f"• … и ещё {len(rows) - 5}\n"
        return text

    vk_text = fmt_cell(vk_users, len(vk_users), "ВК", "📸")
    tt_text = fmt_cell(tt_users, len(tt_users), "TikTok", "🎵")

    text = (
        "📊 <b>Статус бота</b>\n\n"
        f"{vk_text}\n{tt_text}\n"
        "⚙️ <b>Настройки:</b>\n"
        "• Истории ВК: каждые 15 мин\n"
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
    user_input = message.text.strip().lstrip("@")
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
    """Разрешить никнейм ВК в ID (в потоке)."""
    import asyncio

    return await asyncio.to_thread(vk_client.resolve_username, text)


async def _vk_info(user_id: int):
    """Получить информацию о пользователе ВК (в потоке)."""
    import asyncio

    return await asyncio.to_thread(vk_client.get_user_info, user_id)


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
        name = u.get("vk_username") or str(u["vk_user_id"])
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
    """Команда /sync_vk — проверить истории ВК сейчас."""
    await _run_vk_check(message.from_user.id)
    await message.answer("✅ Проверка историй ВК завершена.", reply_markup=get_vk_menu_keyboard())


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

    existed = await db.add_tracked_tiktok(tg_user_id, username)
    if not existed:
        await _safe_answer(
            tg_user_id,
            f"⚠️ Пользователь <b>@{username}</b> уже в списке мониторинга.",
        )
        return

    # Фоновая проверка доступности пользователя. Пользователь НЕ удаляется,
    # даже если сейчас не удалось получить записи: TikTok часто отвечает
    # бот-защитой, и запись, помеченная удалённой, потерялась бы навсегда.
    await _safe_answer(tg_user_id, f"⏳ Проверяю @{username}…")
    ok = await _tt_exists(username)
    if not ok:
        await _safe_answer(
            tg_user_id,
            f"⚠️ Не удалось подтвердить профиль <b>@{username}</b> — "
            "TikTok может временно блокировать запросы (бот-защита).\n"
            "Пользователь оставлен в списке мониторинга; "
            "записи будут приходить, как только доступ восстановится.",
        )
        return

    await _safe_answer(
        tg_user_id,
        f"✅ <b>@{username}</b> добавлен в мониторинг TikTok!\n\n"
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
        text += f"• <b>@{u['tiktok_username']}</b>\n"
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
# Callback-обработчики
# ============================================================

@router.callback_query(F.data == "back_to_main")
async def cb_back_main(callback: CallbackQuery):
    await callback.message.edit_text(
        "👋 <b>Главное меню</b>",
        reply_markup=get_main_menu_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "menu_vk")
async def cb_menu_vk(callback: CallbackQuery):
    await callback.message.edit_text(
        "📸 <b>Мониторинг историй ВК</b>\n\n"
        "• Добавляйте пользователей — пришлю все активные истории\n"
        "• Новые истории приходят автоматически каждые 15 минут",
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
            f"• <b>{u.get('vk_username') or u['vk_user_id']}</b> (ID: {u['vk_user_id']})"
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
    await callback.message.edit_text("⏳ Проверяю истории ВК…")
    await _run_vk_check(callback.from_user.id)
    await callback.message.edit_text("✅ Проверка историй ВК завершена.", reply_markup=get_vk_menu_keyboard())
    await callback.answer()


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
        f"• <b>{u.get('vk_username') or u['vk_user_id']}</b> (ID: {u['vk_user_id']})" for u in users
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
            f"• <b>@{u['tiktok_username']}</b>" for u in users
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
    await callback.message.edit_text("⏳ Проверяю TikTok…")
    users = await db.get_tracked_tiktok(callback.from_user.id)
    for item in users:
        await monitor._check_tiktok_for_user(callback.from_user.id, item)  # noqa: SLF001
    await callback.message.edit_text("✅ Проверка TikTok завершена.", reply_markup=get_tiktok_menu_keyboard())
    await callback.answer()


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
        f"• <b>@{u['tiktok_username']}</b>" for u in users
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
        "⚙️ <b>Общие:</b> /start, /status, /help, /cancel\n\n"
        "Первый показ — все истории, далее — только новые.",
        reply_markup=get_main_menu_keyboard(),
    )
    await callback.answer()