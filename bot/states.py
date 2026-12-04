"""FSM-состояния для бота."""
from aiogram.fsm.state import State, StatesGroup


class AddUserStates(StatesGroup):
    """Ожидание ввода данных при добавлении пользователей."""

    waiting_vk_id = State()       # ВК: ввод ID или ника
    waiting_tiktok = State()      # TikTok: ввод ника


class SettingsStates(StatesGroup):
    """Owner input for VK setting values."""

    waiting_vk_token = State()    # VK: new API token input
    waiting_vk_interval = State()  # VK: check interval in minutes
