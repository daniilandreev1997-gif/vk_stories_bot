"""Owner-only VK settings: persistence, access guards, and no secret leaks.

Run with the standard library test runner (no pytest plugin required):

    python -m unittest tests.test_settings -v
"""
from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot import handlers as handlers_module  # noqa: E402
from bot import keyboards  # noqa: E402
from bot.states import SettingsStates  # noqa: E402
from core.config import Config  # noqa: E402
from core.database import Database  # noqa: E402


# ---------------------------------------------------------------------------
# Lightweight Telegram stubs: handlers only touch these attributes/methods.
# ---------------------------------------------------------------------------

class FakeUser:
    def __init__(self, user_id: int):
        self.id = user_id
        self.username = f"user{user_id}"


class FakeChat:
    def __init__(self, chat_type: str = "private"):
        self.type = chat_type


class FakeMessage:
    def __init__(
        self,
        text: str = "",
        user_id: int = 1,
        chat_type: str = "private",
        delete_error: Exception | None = None,
    ):
        self.text = text
        self.from_user = FakeUser(user_id)
        self.chat = FakeChat(chat_type)
        self.answers: list[str] = []
        self.deleted = False
        self._delete_error = delete_error

    async def answer(self, text, reply_markup=None):
        self.answers.append(text)

    async def edit_text(self, text, reply_markup=None):
        self.answers.append(text)

    async def delete(self):
        self.deleted = True
        if self._delete_error is not None:
            raise self._delete_error


class FakeCallback:
    def __init__(self, data: str, user_id: int = 1, chat_type: str = "private"):
        self.data = data
        self.from_user = FakeUser(user_id)
        self.message = FakeMessage(user_id=user_id, chat_type=chat_type)
        self.answers: list[tuple[str | None, bool]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


class FakeState:
    def __init__(self):
        self.state = None
        self.data: dict = {}

    async def set_state(self, state):
        self.state = state

    async def clear(self):
        self.state = None
        self.data = {}


class FakeVKClient:
    def __init__(self, token: str | None = None):
        self.token = token
        self.resolve_calls: list[str] = []

    def resolve_username(self, value):
        self.resolve_calls.append(value)
        return 1

    def get_user_info(self, user_id):
        return {
            "screen_name": "durov",
            "domain": "durov",
            "first_name": "Pavel",
            "last_name": "Durov",
        }


class FakeMonitor:
    def __init__(self, token: str | None = None, reload_error: Exception | None = None):
        self.vk_client = FakeVKClient(token)
        self.reload_calls = 0
        self.reload_error = reload_error
        self.checked_users: list[int] = []

    async def reload_vk_settings(self):
        self.reload_calls += 1
        if self.reload_error is not None:
            raise self.reload_error

    async def _check_vk_for_user(self, tg_user_id, item):
        self.checked_users.append(tg_user_id)


class SettingsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._saved_owner = Config.BOT_OWNER_ID
        self._saved_token = Config.VK_API_TOKEN
        self._saved_interval = Config.VK_MONITOR_INTERVAL

        Config.BOT_OWNER_ID = 111
        Config.VK_API_TOKEN = ""
        Config.VK_MONITOR_INTERVAL = 15

        self.db = Database(":memory:")
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)

        self.monitor = FakeMonitor()
        handlers_module.db = self.db
        handlers_module.monitor = self.monitor
        handlers_module.vk_client = self.monitor.vk_client
        handlers_module.tiktok_client = None

    async def asyncTearDown(self):
        Config.BOT_OWNER_ID = self._saved_owner
        Config.VK_API_TOKEN = self._saved_token
        Config.VK_MONITOR_INTERVAL = self._saved_interval
        handlers_module.db = None
        handlers_module.monitor = None
        handlers_module.vk_client = None

    # ------------------------------------------------------------------
    # Database persistence contract
    # ------------------------------------------------------------------

    async def test_get_vk_settings_unset_returns_none_pair(self):
        self.assertEqual(await self.db.get_vk_settings(), (None, None))

    async def test_set_vk_token_persists_stripped_value(self):
        await self.db.set_vk_token("  secret-token  ")
        token, interval = await self.db.get_vk_settings()
        self.assertEqual(token, "secret-token")
        self.assertIsNone(interval)

    async def test_blank_vk_token_clears_stored_value(self):
        await self.db.set_vk_token("secret-token")
        await self.db.set_vk_token("   ")
        token, _ = await self.db.get_vk_settings()
        self.assertIsNone(token)

    async def test_set_vk_interval_persists_minutes(self):
        await self.db.set_vk_interval_minutes(45)
        token, interval = await self.db.get_vk_settings()
        self.assertIsNone(token)
        self.assertEqual(interval, 45)

    async def test_get_vk_settings_ignores_non_numeric_interval(self):
        await self.db.set_setting("vk_interval_minutes", "not-a-number")
        _, interval = await self.db.get_vk_settings()
        self.assertIsNone(interval)

    async def test_get_vk_settings_ignores_out_of_range_interval(self):
        for raw in ("0", "1441", "-5"):
            with self.subTest(raw=raw):
                await self.db.set_setting("vk_interval_minutes", raw)
                _, interval = await self.db.get_vk_settings()
                self.assertIsNone(interval)

    async def test_get_vk_settings_returns_both_values(self):
        await self.db.set_vk_token("secret-token")
        await self.db.set_vk_interval_minutes(30)
        self.assertEqual(await self.db.get_vk_settings(), ("secret-token", 30))

    # ------------------------------------------------------------------
    # Access rules: private chat AND BOT_OWNER_ID (0 fails closed)
    # ------------------------------------------------------------------

    def test_can_edit_settings_owner_in_private_chat(self):
        self.assertTrue(handlers_module._can_edit_settings(111, "private"))

    def test_can_edit_settings_rejects_group_chat(self):
        self.assertFalse(handlers_module._can_edit_settings(111, "group"))

    def test_can_edit_settings_rejects_non_owner(self):
        self.assertFalse(handlers_module._can_edit_settings(222, "private"))

    def test_can_edit_settings_owner_zero_fails_closed(self):
        Config.BOT_OWNER_ID = 0
        self.assertFalse(handlers_module._can_edit_settings(0, "private"))
        self.assertFalse(handlers_module._can_edit_settings(111, "private"))

    # ------------------------------------------------------------------
    # Main menu
    # ------------------------------------------------------------------

    def test_main_menu_has_russian_settings_button(self):
        markup = keyboards.get_main_menu_keyboard()
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertIn("settings", callbacks)
        self.assertIn("Настройки", " ".join(labels))

    # ------------------------------------------------------------------
    # /settings and settings callbacks
    # ------------------------------------------------------------------

    async def test_cmd_settings_denied_for_non_owner(self):
        message = FakeMessage(user_id=222)
        await handlers_module.cmd_settings(message)
        self.assertTrue(message.answers)
        self.assertIn("владельц", message.answers[-1].lower())

    async def test_cmd_settings_denied_in_group_chat(self):
        message = FakeMessage(user_id=111, chat_type="group")
        await handlers_module.cmd_settings(message)
        self.assertIn("личн", message.answers[-1].lower())

    async def test_cmd_settings_shows_interval_and_token_status(self):
        message = FakeMessage(user_id=111)
        await handlers_module.cmd_settings(message)
        text = message.answers[-1]
        self.assertIn("15", text)
        self.assertIn("не задан", text)

    async def test_cmd_settings_uses_persisted_interval(self):
        await self.db.set_vk_interval_minutes(42)
        message = FakeMessage(user_id=111)
        await handlers_module.cmd_settings(message)
        self.assertIn("42", message.answers[-1])

    async def test_cmd_settings_never_echoes_token(self):
        await self.db.set_vk_token("super-secret-token")
        self.monitor.vk_client.token = "super-secret-token"
        message = FakeMessage(user_id=111)
        await handlers_module.cmd_settings(message)
        self.assertNotIn("super-secret-token", message.answers[-1])

    async def test_settings_token_callback_denied_in_group_and_no_state(self):
        callback = FakeCallback("settings_token", user_id=111, chat_type="group")
        state = FakeState()
        await handlers_module.cb_settings_token(callback, state)
        self.assertIsNone(state.state)
        self.assertTrue(callback.answers)
        self.assertTrue(callback.answers[-1][1])  # show_alert

    async def test_settings_token_callback_sets_state_for_owner(self):
        callback = FakeCallback("settings_token", user_id=111)
        state = FakeState()
        await handlers_module.cb_settings_token(callback, state)
        self.assertEqual(state.state, SettingsStates.waiting_vk_token)

    async def test_settings_interval_callback_sets_state_for_owner(self):
        callback = FakeCallback("settings_interval", user_id=111)
        state = FakeState()
        await handlers_module.cb_settings_interval(callback, state)
        self.assertEqual(state.state, SettingsStates.waiting_vk_interval)

    async def test_settings_interval_callback_denied_for_non_owner(self):
        callback = FakeCallback("settings_interval", user_id=222)
        state = FakeState()
        await handlers_module.cb_settings_interval(callback, state)
        self.assertIsNone(state.state)

    # ------------------------------------------------------------------
    # Token input: delete message first, persist, reload, never echo
    # ------------------------------------------------------------------

    async def test_process_vk_token_deletes_message_and_saves(self):
        message = FakeMessage("super-secret-token", user_id=111)
        state = FakeState()
        state.state = SettingsStates.waiting_vk_token

        await handlers_module.process_vk_token(message, state)

        self.assertTrue(message.deleted)
        self.assertEqual((await self.db.get_vk_settings())[0], "super-secret-token")
        self.assertEqual(self.monitor.reload_calls, 1)
        self.assertIsNone(state.state)
        self.assertNotIn("super-secret-token", "\n".join(message.answers))

    async def test_process_vk_token_deletion_failure_still_saves_without_leak(self):
        with self.assertLogs("bot.handlers", level="DEBUG") as captured:
            message = FakeMessage(
                "super-secret-token",
                user_id=111,
                delete_error=RuntimeError("delete failed"),
            )
            state = FakeState()
            state.state = SettingsStates.waiting_vk_token
            await handlers_module.process_vk_token(message, state)

        self.assertEqual((await self.db.get_vk_settings())[0], "super-secret-token")
        self.assertEqual(self.monitor.reload_calls, 1)
        self.assertNotIn("super-secret-token", "\n".join(captured.output))
        self.assertNotIn("super-secret-token", "\n".join(message.answers))

    async def test_process_vk_token_blank_is_rejected(self):
        message = FakeMessage("   ", user_id=111)
        state = FakeState()
        state.state = SettingsStates.waiting_vk_token

        await handlers_module.process_vk_token(message, state)

        self.assertIsNone((await self.db.get_vk_settings())[0])
        self.assertEqual(self.monitor.reload_calls, 0)
        self.assertIn("пуст", message.answers[-1].lower())

    async def test_process_vk_token_requires_owner(self):
        message = FakeMessage("super-secret-token", user_id=222)
        state = FakeState()
        state.state = SettingsStates.waiting_vk_token

        await handlers_module.process_vk_token(message, state)

        self.assertIsNone((await self.db.get_vk_settings())[0])
        self.assertEqual(self.monitor.reload_calls, 0)
        self.assertIsNone(state.state)

    async def test_process_vk_token_db_error_does_not_leak_secret(self):
        async def _boom(_token):
            raise RuntimeError("database write failed")

        message = FakeMessage("super-secret-token", user_id=111)
        state = FakeState()
        state.state = SettingsStates.waiting_vk_token

        with mock.patch.object(self.db, "set_vk_token", _boom):
            with self.assertLogs("bot.handlers", level="DEBUG") as captured:
                await handlers_module.process_vk_token(message, state)

        self.assertNotIn("super-secret-token", "\n".join(message.answers))
        self.assertNotIn("super-secret-token", "\n".join(captured.output))
        self.assertEqual(self.monitor.reload_calls, 0)
        self.assertIsNone(state.state)

    async def test_process_vk_token_reload_failure_keeps_saved_value(self):
        self.monitor.reload_error = RuntimeError("reload failed")
        message = FakeMessage("super-secret-token", user_id=111)
        state = FakeState()
        state.state = SettingsStates.waiting_vk_token

        with self.assertLogs("bot.handlers", level="DEBUG") as captured:
            await handlers_module.process_vk_token(message, state)

        self.assertEqual((await self.db.get_vk_settings())[0], "super-secret-token")
        self.assertNotIn("super-secret-token", "\n".join(message.answers))
        self.assertNotIn("super-secret-token", "\n".join(captured.output))

    # ------------------------------------------------------------------
    # Interval input: 1..1440 minutes
    # ------------------------------------------------------------------

    async def test_process_vk_interval_saves_valid_value(self):
        message = FakeMessage("30", user_id=111)
        state = FakeState()
        state.state = SettingsStates.waiting_vk_interval

        await handlers_module.process_vk_interval(message, state)

        self.assertEqual((await self.db.get_vk_settings())[1], 30)
        self.assertEqual(self.monitor.reload_calls, 1)
        self.assertIsNone(state.state)

    async def test_process_vk_interval_accepts_boundaries(self):
        for raw, expected in (("1", 1), ("1440", 1440)):
            with self.subTest(raw=raw):
                await self.db.set_vk_interval_minutes(7)
                message = FakeMessage(raw, user_id=111)
                state = FakeState()
                state.state = SettingsStates.waiting_vk_interval
                await handlers_module.process_vk_interval(message, state)
                self.assertEqual((await self.db.get_vk_settings())[1], expected)

    async def test_process_vk_interval_rejects_out_of_range(self):
        for raw in ("0", "1441", "abc", "-5", ""):
            with self.subTest(raw=raw):
                message = FakeMessage(raw, user_id=111)
                state = FakeState()
                state.state = SettingsStates.waiting_vk_interval
                await handlers_module.process_vk_interval(message, state)
                self.assertIsNone((await self.db.get_vk_settings())[1])
                self.assertEqual(self.monitor.reload_calls, 0)
                self.assertIn("1", message.answers[-1])

    async def test_process_vk_interval_requires_owner(self):
        message = FakeMessage("30", user_id=222)
        state = FakeState()
        state.state = SettingsStates.waiting_vk_interval

        await handlers_module.process_vk_interval(message, state)

        self.assertIsNone((await self.db.get_vk_settings())[1])
        self.assertIsNone(state.state)

    # ------------------------------------------------------------------
    # Runtime API operations without an effective token
    # ------------------------------------------------------------------

    async def test_sync_vk_without_token_shows_russian_message(self):
        message = FakeMessage(user_id=111)
        await handlers_module.cmd_sync_vk(message)
        self.assertIn("токен", message.answers[-1].lower())
        self.assertEqual(self.monitor.checked_users, [])

    async def test_sync_vk_with_config_token_runs_check(self):
        Config.VK_API_TOKEN = "config-token"
        await self.db.add_tracked_user(111, 1, "durov")
        message = FakeMessage(user_id=111)
        await handlers_module.cmd_sync_vk(message)
        self.assertEqual(self.monitor.checked_users, [111])

    async def test_process_vk_user_without_token_does_not_call_api(self):
        message = FakeMessage("durov", user_id=111)
        state = FakeState()
        state.state = handlers_module.AddUserStates.waiting_vk_id

        await handlers_module.process_vk_user(message, state)

        self.assertIn("токен", message.answers[-1].lower())
        self.assertEqual(self.monitor.vk_client.resolve_calls, [])
        self.assertIsNone(state.state)

    # ------------------------------------------------------------------
    # VK API-triggering handlers are owner-only/private-chat too
    # ------------------------------------------------------------------

    async def test_cmd_add_denied_for_non_owner(self):
        message = FakeMessage("/add", user_id=222)
        state = FakeState()
        await handlers_module.cmd_add(message, state)
        self.assertIsNone(state.state)
        self.assertIn("владельц", message.answers[-1].lower())

    async def test_cmd_add_allowed_for_owner(self):
        Config.VK_API_TOKEN = "config-token"
        message = FakeMessage("/add", user_id=111)
        state = FakeState()
        await handlers_module.cmd_add(message, state)
        self.assertEqual(state.state, handlers_module.AddUserStates.waiting_vk_id)

    async def test_cmd_add_without_token_does_not_enter_state(self):
        message = FakeMessage("/add", user_id=111)
        state = FakeState()
        await handlers_module.cmd_add(message, state)
        self.assertIsNone(state.state)
        self.assertIn("токен", message.answers[-1].lower())

    async def test_cmd_sync_vk_denied_for_non_owner(self):
        Config.VK_API_TOKEN = "config-token"
        await self.db.add_tracked_user(222, 1, "durov")
        message = FakeMessage("/sync_vk", user_id=222)
        await handlers_module.cmd_sync_vk(message)
        self.assertEqual(self.monitor.checked_users, [])
        self.assertIn("владельц", message.answers[-1].lower())

    async def test_cmd_sync_vk_denied_in_group_chat(self):
        Config.VK_API_TOKEN = "config-token"
        await self.db.add_tracked_user(111, 1, "durov")
        message = FakeMessage("/sync_vk", user_id=111, chat_type="group")
        await handlers_module.cmd_sync_vk(message)
        self.assertEqual(self.monitor.checked_users, [])

    async def test_process_vk_user_denied_for_non_owner(self):
        Config.VK_API_TOKEN = "config-token"
        message = FakeMessage("durov", user_id=222)
        state = FakeState()
        state.state = handlers_module.AddUserStates.waiting_vk_id

        await handlers_module.process_vk_user(message, state)

        self.assertEqual(self.monitor.vk_client.resolve_calls, [])
        self.assertIsNone(state.state)

    async def test_vk_add_callback_denied_in_group_chat(self):
        Config.VK_API_TOKEN = "config-token"
        callback = FakeCallback("vk_add", user_id=111, chat_type="group")
        state = FakeState()
        await handlers_module.cb_vk_add(callback, state)
        self.assertIsNone(state.state)

    async def test_vk_sync_callback_denied_for_non_owner(self):
        Config.VK_API_TOKEN = "config-token"
        callback = FakeCallback("vk_sync", user_id=222)
        await handlers_module.cb_vk_sync(callback)
        self.assertEqual(self.monitor.checked_users, [])

    # ------------------------------------------------------------------
    # Helpers used by the handlers
    # ------------------------------------------------------------------

    def test_parse_interval_minutes(self):
        parse = handlers_module._parse_interval_minutes
        self.assertEqual(parse("1"), 1)
        self.assertEqual(parse(" 1440 "), 1440)
        self.assertIsNone(parse("0"))
        self.assertIsNone(parse("1441"))
        self.assertIsNone(parse("abc"))
        self.assertIsNone(parse(""))
        self.assertIsNone(parse("1.5"))

    def test_looks_like_vk_token(self):
        looks = handlers_module._looks_like_vk_token
        self.assertTrue(looks("vk1.a.abcdef"))
        self.assertFalse(looks(""))
        self.assertFalse(looks("   "))
        self.assertFalse(looks("two words"))
        self.assertFalse(looks("line\nbreak"))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    unittest.main(verbosity=2)
