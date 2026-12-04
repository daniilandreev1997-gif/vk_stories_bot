"""Offline routing tests for the owner-only VK settings flow.

These tests drive a real ``aiogram.Dispatcher`` through ``feed_update`` with a
fake bot session, so the production filters, FSM middleware, callback IDs and
Telegram method calls are exercised end to end without any network access.

The callback IDs are discovered from the real keyboards instead of being
hardcoded, and are then fed back into the dispatcher as Telegram updates.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot import handlers as handlers_module  # noqa: E402
from bot import keyboards  # noqa: E402
from bot.states import SettingsStates  # noqa: E402
from core.config import Config  # noqa: E402
from core.database import Database  # noqa: E402

OWNER_ID = 111
NON_OWNER_ID = 222
PRIVATE_CHAT_ID = OWNER_ID
GROUP_CHAT_ID = -1001234567890

# Valid-format token, obviously not a real credential.
BOT_TOKEN = "123456789:offline-test"
SECRET_VK_TOKEN = "vk1.a.offline-test-token"


class FakeSession(BaseSession):
    """In-memory Bot API session: records calls, never touches the network."""

    def __init__(self) -> None:
        super().__init__()
        self.methods: list[object] = []
        # Set to True to make the next AnswerCallbackQuery fail the way
        # Telegram does for an expired callback query.
        self.reject_stale_ack = False

    async def close(self) -> None:
        pass

    async def make_request(self, bot, method, timeout=None):
        if type(method).__name__ == "AnswerCallbackQuery" and self.reject_stale_ack:
            self.methods.append(method)
            raise TelegramBadRequest(
                method, "Bad Request: query is too old and response timeout expired or query ID is invalid"
            )
        self.methods.append(method)
        if type(method).__name__ == "GetMe":
            return User(
                id=bot.id, is_bot=True, first_name="TestBot", username="testbot"
            )
        # Handlers only care that the awaited method succeeded; they never read
        # the returned Telegram object.
        return True

    async def stream_content(self, *args, **kwargs):  # pragma: no cover
        yield b""

    def named(self, name: str) -> list[object]:
        return [method for method in self.methods if type(method).__name__ == name]


class FakeVKClient:
    def __init__(self) -> None:
        self.token = ""


class FakeMonitor:
    """Compatible stand-in injected at the handler routing boundary."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.vk_client = FakeVKClient()
        self.tiktok_client = None
        self.reload_calls = 0
        self.checked_users: list[int] = []
        self.check_error: Exception | None = None
        self.before_check = None

    async def reload_vk_settings(self) -> None:
        self.reload_calls += 1
        token, _ = await self.db.get_vk_settings()
        self.vk_client.token = token or ""

    async def _check_vk_for_user(self, tg_user_id, item):
        if self.before_check is not None:
            await self.before_check()
        self.checked_users.append(tg_user_id)
        if self.check_error is not None:
            raise self.check_error


class Harness:
    def __init__(self, bot, dp, db, monitor, session) -> None:
        self.bot = bot
        self.dp = dp
        self.db = db
        self.monitor = monitor
        self.session = session
        self._update_id = 0

    def _next_update_id(self) -> int:
        self._update_id += 1
        return self._update_id

    def state_key(self, user_id: int, chat_id: int) -> StorageKey:
        return StorageKey(bot_id=self.bot.id, chat_id=chat_id, user_id=user_id)

    async def feed_callback(
        self,
        data: str,
        *,
        user_id: int = OWNER_ID,
        chat_id: int = PRIVATE_CHAT_ID,
        chat_type: str = "private",
        message_id: int = 10,
        with_message: bool = True,
    ):
        user = User(id=user_id, is_bot=False, first_name="User", username="user")
        message = None
        if with_message:
            chat = Chat(id=chat_id, type=chat_type)
            message = Message(
                message_id=message_id,
                date=datetime.now(timezone.utc),
                chat=chat,
                from_user=user,
            )
        update = Update(
            update_id=self._next_update_id(),
            callback_query=CallbackQuery(
                id=f"callback-{self._update_id}",
                from_user=user,
                chat_instance="chat-instance",
                data=data,
                message=message,
            ),
        )
        return await self.dp.feed_update(self.bot, update)

    async def feed_message(
        self,
        text: str,
        *,
        user_id: int = OWNER_ID,
        chat_id: int = PRIVATE_CHAT_ID,
        chat_type: str = "private",
        message_id: int = 11,
    ):
        user = User(id=user_id, is_bot=False, first_name="User", username="user")
        chat = Chat(id=chat_id, type=chat_type)
        message = Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=chat,
            from_user=user,
            text=text,
        )
        update = Update(
            update_id=self._next_update_id(),
            message=message,
        )
        return await self.dp.feed_update(self.bot, update)

    async def state_of(self, user_id: int, chat_id: int):
        return await self.dp.storage.get_state(self.state_key(user_id, chat_id))


@pytest_asyncio.fixture
async def harness(monkeypatch):
    monkeypatch.setattr(Config, "BOT_OWNER_ID", OWNER_ID)
    monkeypatch.setattr(Config, "VK_API_TOKEN", "")
    monkeypatch.setattr(Config, "VK_MONITOR_INTERVAL", 15)

    db = Database(":memory:")
    await db.connect()
    monitor = FakeMonitor(db)
    monkeypatch.setattr(handlers_module, "db", db)
    monkeypatch.setattr(handlers_module, "monitor", monitor)
    monkeypatch.setattr(handlers_module, "vk_client", monitor.vk_client)
    monkeypatch.setattr(handlers_module, "tiktok_client", None)

    session = FakeSession()
    bot = Bot(
        BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(
        storage=MemoryStorage(),
        events_isolation=SimpleEventIsolation(),
    )
    previous_parent = handlers_module.router.parent_router
    dp.include_router(handlers_module.router)
    try:
        yield Harness(bot, dp, db, monitor, session)
    finally:
        # The production router is module-level, so detach it after each test
        # to keep fixtures independent (aiogram forbids attaching it twice).
        handlers_module.router._parent_router = previous_parent  # noqa: SLF001
        await dp.storage.close()
        await db.close()
        await session.close()


def _callback_ids(markup: InlineKeyboardMarkup | None) -> set[str]:
    assert isinstance(markup, InlineKeyboardMarkup), f"expected markup, got {markup!r}"
    return {
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data is not None
    }


def _require_callback(markup: InlineKeyboardMarkup | None, expected: str) -> str:
    ids = _callback_ids(markup)
    assert expected in ids, f"expected {expected!r} in real keyboard IDs {ids!r}"
    return expected


@pytest.mark.asyncio
async def test_owner_private_settings_button_enters_token_input_and_persists(harness):
    # Discover the production callback ID from the real main-menu keyboard.
    settings_id = _require_callback(
        keyboards.get_main_menu_keyboard(), "settings"
    )
    assert settings_id == "settings"

    result = await harness.feed_callback(settings_id)
    assert result is not UNHANDLED

    settings_edits = harness.session.named("EditMessageText")
    assert len(settings_edits) == 1
    assert "Настройки VK" in settings_edits[0].text
    assert "не задан" in settings_edits[0].text
    assert await harness.state_of(OWNER_ID, PRIVATE_CHAT_ID) is None

    # The token prompt button must exist in the real settings keyboard.
    token_id = _require_callback(
        settings_edits[0].reply_markup, "settings_token"
    )
    assert token_id == "settings_token"

    await harness.feed_callback(token_id)
    assert (
        await harness.state_of(OWNER_ID, PRIVATE_CHAT_ID)
        == SettingsStates.waiting_vk_token.state
    )
    token_prompt = harness.session.named("EditMessageText")[-1]
    assert "токен" in token_prompt.text.lower()

    await harness.feed_message(SECRET_VK_TOKEN)

    stored_token, _ = await harness.db.get_vk_settings()
    assert stored_token == SECRET_VK_TOKEN
    assert harness.monitor.reload_calls == 1
    assert await harness.state_of(OWNER_ID, PRIVATE_CHAT_ID) is None

    deletes = harness.session.named("DeleteMessage")
    assert len(deletes) == 1
    assert deletes[0].chat_id == PRIVATE_CHAT_ID
    assert deletes[0].message_id == 11

    confirmation = harness.session.named("SendMessage")[-1]
    assert "сохранён" in confirmation.text
    assert SECRET_VK_TOKEN not in confirmation.text

    answers = harness.session.named("AnswerCallbackQuery")
    assert len(answers) == 2
    assert all(not answer.show_alert for answer in answers)

    # Re-open settings through real routing: the stored token must now show.
    await harness.feed_callback(settings_id)
    reopened = harness.session.named("EditMessageText")[-1]
    assert "задан" in reopened.text
    assert "не задан" not in reopened.text
    assert SECRET_VK_TOKEN not in reopened.text


@pytest.mark.asyncio
@pytest.mark.parametrize("back", ["settings", "back_to_main"])
async def test_back_cancels_pending_token_input(harness, back):
    await harness.feed_callback("settings_token")
    assert await harness.state_of(OWNER_ID, PRIVATE_CHAT_ID) == SettingsStates.waiting_vk_token.state
    await harness.feed_callback(back)
    assert await harness.state_of(OWNER_ID, PRIVATE_CHAT_ID) is None
    assert await harness.feed_message("ordinary message") is UNHANDLED
    assert await harness.db.get_vk_settings() == (None, None)
    assert harness.session.named("DeleteMessage") == []


@pytest.mark.asyncio
async def test_owner_private_interval_button_enters_interval_input_and_persists(harness):
    settings_id = _require_callback(keyboards.get_main_menu_keyboard(), "settings")
    await harness.feed_callback(settings_id)

    interval_id = _require_callback(
        harness.session.named("EditMessageText")[-1].reply_markup,
        "settings_interval",
    )
    assert interval_id == "settings_interval"

    await harness.feed_callback(interval_id)
    assert (
        await harness.state_of(OWNER_ID, PRIVATE_CHAT_ID)
        == SettingsStates.waiting_vk_interval.state
    )
    interval_prompt = harness.session.named("EditMessageText")[-1]
    assert "Интервал" in interval_prompt.text
    assert "1440" in interval_prompt.text

    await harness.feed_message("37")

    _, stored_interval = await harness.db.get_vk_settings()
    assert stored_interval == 37
    assert harness.monitor.reload_calls == 1
    assert await harness.state_of(OWNER_ID, PRIVATE_CHAT_ID) is None

    confirmation = harness.session.named("SendMessage")[-1]
    assert "37" in confirmation.text
    assert "Интервал" in confirmation.text or "интервал" in confirmation.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_id", "chat_id", "chat_type"),
    [
        pytest.param(NON_OWNER_ID, NON_OWNER_ID, "private", id="non-owner-private"),
        pytest.param(OWNER_ID, GROUP_CHAT_ID, "group", id="owner-group-chat"),
    ],
)
async def test_unauthorized_callback_cannot_enter_token_input_or_persist(
    harness, user_id, chat_id, chat_type
):
    settings_id = _require_callback(keyboards.get_main_menu_keyboard(), "settings")
    result = await harness.feed_callback(
        settings_id, user_id=user_id, chat_id=chat_id, chat_type=chat_type
    )
    assert result is not UNHANDLED

    # Denied callbacks must not render the settings menu.
    assert harness.session.named("EditMessageText") == []
    denied = harness.session.named("AnswerCallbackQuery")[-1]
    assert denied.show_alert is True
    assert denied.text and "владельц" in denied.text.lower()
    assert await harness.state_of(user_id, chat_id) is None

    # Even a known callback ID must not open token input for this chat/user.
    await harness.feed_callback(
        "settings_token", user_id=user_id, chat_id=chat_id, chat_type=chat_type
    )
    assert await harness.state_of(user_id, chat_id) is None
    assert harness.session.named("EditMessageText") == []
    assert harness.session.named("AnswerCallbackQuery")[-1].show_alert is True

    # The interval callback is denied the same way.
    await harness.feed_callback(
        "settings_interval", user_id=user_id, chat_id=chat_id, chat_type=chat_type
    )
    assert await harness.state_of(user_id, chat_id) is None
    assert harness.session.named("EditMessageText") == []
    assert harness.session.named("AnswerCallbackQuery")[-1].show_alert is True

    # Without an FSM state the token message is not routed to the token handler.
    result = await harness.feed_message(
        SECRET_VK_TOKEN, user_id=user_id, chat_id=chat_id, chat_type=chat_type
    )
    assert result is UNHANDLED
    assert harness.session.named("DeleteMessage") == []
    assert harness.session.named("SendMessage") == []

    stored_token, _ = await harness.db.get_vk_settings()
    assert stored_token is None
    assert harness.monitor.reload_calls == 0
    assert len(harness.session.named("AnswerCallbackQuery")) == 3


@pytest.mark.asyncio
async def test_unconfigured_owner_id_fails_closed_through_dispatcher(
    harness, monkeypatch
):
    monkeypatch.setattr(Config, "BOT_OWNER_ID", 0)

    result = await harness.feed_callback("settings_token")
    assert result is not UNHANDLED
    assert harness.session.named("EditMessageText") == []
    denied = harness.session.named("AnswerCallbackQuery")[-1]
    assert denied.show_alert is True
    assert await harness.state_of(OWNER_ID, PRIVATE_CHAT_ID) is None

    result = await harness.feed_message(SECRET_VK_TOKEN)
    assert result is UNHANDLED
    assert harness.session.named("DeleteMessage") == []
    assert (await harness.db.get_vk_settings())[0] is None
    assert harness.monitor.reload_calls == 0


@pytest.mark.asyncio
async def test_callback_without_message_cannot_enter_token_input(harness):
    # A forwarded/inaccessible callback has no message, so there is no chat
    # context. The owner check must fail closed instead of raising.
    result = await harness.feed_callback("settings_token", with_message=False)
    assert result is not UNHANDLED
    assert harness.session.named("EditMessageText") == []
    denied = harness.session.named("AnswerCallbackQuery")[-1]
    assert denied.show_alert is True
    assert denied.text and "владельц" in denied.text.lower()
    assert await harness.state_of(OWNER_ID, PRIVATE_CHAT_ID) is None

    result = await harness.feed_message(SECRET_VK_TOKEN)
    assert result is UNHANDLED
    assert harness.session.named("DeleteMessage") == []
    assert (await harness.db.get_vk_settings())[0] is None
    assert harness.monitor.reload_calls == 0


# ---------------------------------------------------------------------------
# vk_sync callback: acknowledge before the slow VK pass
# ---------------------------------------------------------------------------

async def _seed_tracked_user(harness) -> None:
    await harness.db.add_tracked_user(OWNER_ID, 1, "durov")


def _enable_vk_token(harness) -> None:
    """Give the handler a valid effective VK token so it proceeds to sync."""
    harness.monitor.vk_client.token = SECRET_VK_TOKEN


def _method_order(session, *names: str) -> list[str]:
    """Return the recorded Bot API calls, keeping only the named ones."""
    return [
        type(method).__name__
        for method in session.methods
        if type(method).__name__ in names
    ]


@pytest.mark.asyncio
async def test_vk_sync_acknowledges_before_slow_vk_check(harness):
    _require_callback(keyboards.get_vk_menu_keyboard(), "vk_sync")
    await _seed_tracked_user(harness)
    _enable_vk_token(harness)

    async def slow_check() -> None:
        # By the time the VK pass starts the callback must already be
        # acknowledged, otherwise Telegram rejects the late answer().
        assert harness.session.named("AnswerCallbackQuery"), "ack must precede VK check"

    harness.monitor.before_check = slow_check

    result = await harness.feed_callback("vk_sync")
    assert result is not UNHANDLED

    order = _method_order(harness.session, "AnswerCallbackQuery", "EditMessageText")
    assert order[0] == "AnswerCallbackQuery", order
    assert order[1:] == ["EditMessageText", "EditMessageText"], order
    answers = harness.session.named("AnswerCallbackQuery")
    assert len(answers) == 1
    assert not answers[0].show_alert
    assert harness.monitor.checked_users == [OWNER_ID]
    # The final status edit is the last Telegram call, after the VK pass.
    final = harness.session.named("EditMessageText")[-1]
    assert "завершена" in final.text


@pytest.mark.asyncio
async def test_vk_sync_survives_stale_callback_ack(harness):
    _require_callback(keyboards.get_vk_menu_keyboard(), "vk_sync")
    await _seed_tracked_user(harness)
    _enable_vk_token(harness)
    harness.session.reject_stale_ack = True

    result = await harness.feed_callback("vk_sync")

    # A rejected (expired) acknowledgement must not abort the sync: the VK
    # check still runs and the message still gets its final status update.
    assert result is not UNHANDLED
    assert harness.session.named("AnswerCallbackQuery")
    assert harness.monitor.checked_users == [OWNER_ID]
    final = harness.session.named("EditMessageText")[-1]
    assert "завершена" in final.text


@pytest.mark.asyncio
async def test_vk_sync_reports_failure_without_late_ack(harness):
    _require_callback(keyboards.get_vk_menu_keyboard(), "vk_sync")
    await _seed_tracked_user(harness)
    _enable_vk_token(harness)
    harness.monitor.check_error = RuntimeError("VK down")

    result = await harness.feed_callback("vk_sync")

    assert result is not UNHANDLED
    # Exactly one ack, sent before the failing work; no second late ack.
    assert len(harness.session.named("AnswerCallbackQuery")) == 1
    assert harness.monitor.checked_users == [OWNER_ID]
    last = harness.session.named("EditMessageText")[-1]
    assert "Не удалось" in last.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_id", "chat_id", "chat_type"),
    [
        pytest.param(NON_OWNER_ID, NON_OWNER_ID, "private", id="non-owner"),
        pytest.param(OWNER_ID, GROUP_CHAT_ID, "group", id="owner-group"),
    ],
)
async def test_vk_sync_stays_owner_only(harness, user_id, chat_id, chat_type):
    await _seed_tracked_user(harness)
    _enable_vk_token(harness)

    await harness.feed_callback(
        "vk_sync", user_id=user_id, chat_id=chat_id, chat_type=chat_type
    )

    assert harness.monitor.checked_users == []
    assert harness.session.named("EditMessageText") == []
    denied = harness.session.named("AnswerCallbackQuery")
    assert len(denied) == 1
    assert denied[0].show_alert is True


@pytest.mark.asyncio
async def test_vk_sync_without_token_acks_and_skips_work(harness):
    await _seed_tracked_user(harness)

    await harness.feed_callback("vk_sync")

    assert harness.monitor.checked_users == []
    assert harness.session.named("EditMessageText") == []
    answers = harness.session.named("AnswerCallbackQuery")
    assert len(answers) == 1
    assert answers[0].show_alert is True
    assert answers[0].text and "токен" in answers[0].text.lower()


@pytest.mark.asyncio
async def test_tiktok_sync_acknowledges_before_editing(harness):
    await harness.feed_callback("tt_sync")
    assert _method_order(harness.session, "AnswerCallbackQuery", "EditMessageText") == [
        "AnswerCallbackQuery", "EditMessageText", "EditMessageText",
    ]
