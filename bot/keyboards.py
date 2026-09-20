"""Клавиатуры для бота."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.database import Database


def get_main_menu_keyboard() -> InlineKeyboardMarkup:
    """Главное меню."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📸 Истории ВК", callback_data="menu_vk"),
            InlineKeyboardButton(text="🎵 TikTok", callback_data="menu_tiktok"),
        ],
        [
            InlineKeyboardButton(text="📊 Статус", callback_data="status"),
            InlineKeyboardButton(text="❓ Помощь", callback_data="help"),
        ],
    ])


def get_vk_menu_keyboard() -> InlineKeyboardMarkup:
    """Меню управления мониторингом ВК."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="➕ Добавить", callback_data="vk_add"),
            InlineKeyboardButton(text="📋 Список", callback_data="vk_list"),
        ],
        [
            InlineKeyboardButton(text="🔄 Показать все истории", callback_data="vk_sync"),
            InlineKeyboardButton(text="🗑️ Очистить", callback_data="vk_clear"),
        ],
        [
            InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_main"),
        ],
    ])


def get_tiktok_menu_keyboard() -> InlineKeyboardMarkup:
    """Меню управления мониторингом TikTok."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="➕ Добавить", callback_data="tt_add"),
            InlineKeyboardButton(text="📋 Список", callback_data="tt_list"),
        ],
        [
            InlineKeyboardButton(text="🔄 Проверить сейчас", callback_data="tt_sync"),
            InlineKeyboardButton(text="🗑️ Очистить", callback_data="tt_clear"),
        ],
        [
            InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_main"),
        ],
    ])


async def get_vk_list_keyboard(db: Database, tg_user_id: int) -> InlineKeyboardMarkup:
    """Клавиатура со списком отслеживаемых пользователей ВК."""
    users = await db.get_tracked_users(tg_user_id)
    rows = [
        [InlineKeyboardButton(
            text=f"❌ {u['vk_username'] or u['vk_user_id']} (ID {u['vk_user_id']})",
            callback_data=f"vk_remove_{u['vk_user_id']}",
        )]
        for u in users
    ]
    rows.append([InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_vk")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def get_tiktok_list_keyboard(db: Database, tg_user_id: int) -> InlineKeyboardMarkup:
    """Клавиатура со списком отслеживаемых пользователей TikTok."""
    users = await db.get_tracked_tiktok(tg_user_id)
    rows = [
        [InlineKeyboardButton(
            text=f"❌ @{u['tiktok_username']}",
            callback_data=f"tt_remove_{u['tiktok_username']}",
        )]
        for u in users
    ]
    rows.append([InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_tiktok")])
    return InlineKeyboardMarkup(inline_keyboard=rows)