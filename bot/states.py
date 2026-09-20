"""FSM-состояния для бота."""
from aiogram.fsm.state import State, StatesGroup


class AddUserStates(StatesGroup):
    """Ожидание ввода данных при добавлении пользователей."""

    waiting_vk_id = State()       # ВК: ввод ID или ника
    waiting_tiktok = State()      # TikTok: ввод ника