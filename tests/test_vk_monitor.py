"""Tests for VK profile/story monitoring and the VK API client.

Run with the standard library test runner (no pytest plugin required):

    python -m unittest tests.test_vk_monitor -v
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import monitor as monitor_module  # noqa: E402
from core.config import Config  # noqa: E402
from core.database import Database  # noqa: E402
from core.vk_client import VKClient  # noqa: E402


class FakeBot:
    def __init__(self):
        self.messages: list[tuple[int, str]] = []
        self.photos: list[tuple[int, object, str]] = []
        self.videos: list[tuple[int, object, str]] = []
        self.media_groups: list[tuple[int, list]] = []
        self.fail_messages = 0
        self.delay = 0.0

    async def send_message(self, chat_id, text, **kwargs):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail_messages:
            self.fail_messages -= 1
            raise RuntimeError("telegram unavailable")
        self.messages.append((chat_id, text))

    async def send_photo(self, chat_id, photo, caption=""):
        self.photos.append((chat_id, photo, caption))

    async def send_video(self, chat_id, video, caption="", **kwargs):
        self.videos.append((chat_id, video, caption))

    async def send_media_group(self, chat_id, media):
        self.media_groups.append((chat_id, media))


class FakeDownloader:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.cleaned: list[Path] = []

    def download(self, _url):
        return self.path

    def cleanup(self, path):
        self.cleaned.append(path)


class FakeVK:
    def __init__(self, token: str | None = "test-token"):
        self.token = token
        self.profile: dict | None = {}
        self.stories: list[dict] = []
        self.wall_posts: list[dict] | None = []
        self.profile_calls = 0
        self.story_calls = 0
        self.wall_calls = 0

    def get_user_profile(self, _user_id):
        self.profile_calls += 1
        return self.profile

    def get_stories(self, _user_id):
        self.story_calls += 1
        return list(self.stories)

    def get_wall_posts(self, _user_id):
        self.wall_calls += 1
        return self.wall_posts


class FakeTikTok:
    def __init__(self):
        self.calls = 0

    def get_user_videos(self, _username):
        self.calls += 1
        return []


class FakeScheduler:
    def __init__(self, running: bool):
        self.running = running
        self.reschedules: list[tuple] = []

    def reschedule_job(self, job_id, **kwargs):
        self.reschedules.append((job_id, kwargs))


class VKMonitorTestCase(unittest.IsolatedAsyncioTestCase):
    OWNER = 111
    VK_ID = 1

    async def asyncSetUp(self):
        self._saved = {
            "BOT_OWNER_ID": Config.BOT_OWNER_ID,
            "VK_API_TOKEN": Config.VK_API_TOKEN,
            "VK_MONITOR_INTERVAL": Config.VK_MONITOR_INTERVAL,
            "MEDIA_DIR": Config.MEDIA_DIR,
        }
        self._tmp = tempfile.TemporaryDirectory()
        Config.MEDIA_DIR = Path(self._tmp.name) / "media"
        Config.BOT_OWNER_ID = self.OWNER
        Config.VK_API_TOKEN = ""
        Config.VK_MONITOR_INTERVAL = 15

        self.db = Database(":memory:")
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)

        self.bot = FakeBot()
        self.vk = FakeVK()
        self.tiktok = FakeTikTok()
        self.downloader = FakeDownloader()
        self.monitor = monitor_module.StoriesMonitor(bot=self.bot, db=self.db)
        self.monitor.vk_client = self.vk
        self.monitor.tiktok_client = self.tiktok
        self.monitor.downloader = self.downloader

        self.wall_calls: list[tuple] = []

        async def _fake_wall(bot, db, vk_client, tg_user_id, tracked):
            self.wall_calls.append((bot, db, vk_client, tg_user_id, tracked))

        self._saved_wall = monitor_module.check_vk_posts
        monitor_module.check_vk_posts = _fake_wall

    async def asyncTearDown(self):
        monitor_module.check_vk_posts = self._saved_wall
        Config.BOT_OWNER_ID = self._saved["BOT_OWNER_ID"]
        Config.VK_API_TOKEN = self._saved["VK_API_TOKEN"]
        Config.VK_MONITOR_INTERVAL = self._saved["VK_MONITOR_INTERVAL"]
        Config.MEDIA_DIR = self._saved["MEDIA_DIR"]
        self._tmp.cleanup()

    async def _track(self, username: str = "user") -> dict:
        await self.db.upsert_user(self.OWNER)
        await self.db.add_tracked_user(self.OWNER, self.VK_ID, username)
        tracked = await self.db.get_tracked_users(self.OWNER)
        return tracked[0]

    async def _baseline(self, tracked: dict, profile: dict) -> None:
        self.vk.profile = profile
        await self.monitor._check_vk_for_user(self.OWNER, tracked)

    # ------------------------------------------------------------------
    # Profile monitoring
    # ------------------------------------------------------------------

    async def test_first_profile_check_is_silent_baseline(self):
        tracked = await self._track()
        await self._baseline(tracked, {"first_name": "Ann", "status": "hello"})

        self.assertEqual(self.bot.messages, [])
        snapshot = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)
        self.assertEqual(snapshot["fields"]["status"], "hello")
        self.assertEqual(snapshot["_tracked_id"], tracked["id"])
        self.assertEqual(len(self.wall_calls), 1)

    async def test_profile_change_is_escaped_and_persisted(self):
        tracked = await self._track()
        await self._baseline(tracked, {"first_name": "Ann", "status": "hello"})

        self.vk.profile = {"first_name": "Ann", "status": '<b>Hi</b> & "bye"'}
        await self.monitor._check_vk_for_user(self.OWNER, tracked)

        self.assertEqual(len(self.bot.messages), 1)
        text = self.bot.messages[0][1]
        self.assertIn("Статус", text)
        self.assertIn("&lt;b&gt;Hi&lt;/b&gt; &amp; &quot;bye&quot;", text)
        self.assertNotIn("<b>Hi</b>", text)
        snapshot = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)
        self.assertEqual(snapshot["fields"]["status"], '<b>Hi</b> & "bye"')

    async def test_explicit_empty_field_tracks_removal(self):
        tracked = await self._track()
        await self._baseline(tracked, {"first_name": "Ann", "status": "hello"})

        self.vk.profile = {"first_name": "Ann", "status": ""}
        await self.monitor._check_vk_for_user(self.OWNER, tracked)

        self.assertEqual(len(self.bot.messages), 1)
        self.assertIn("удалено", self.bot.messages[0][1])
        snapshot = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)
        self.assertEqual(snapshot["fields"]["status"], "")

    async def test_missing_optional_field_is_not_a_change_or_removal(self):
        tracked = await self._track()
        await self._baseline(tracked, {"first_name": "Ann", "status": "hello"})

        # VK omitted status (privacy / incomplete optional field): no notice,
        # and the last known value is retained so a later unchanged value is
        # not reported as an add.
        self.vk.profile = {"first_name": "Ann"}
        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        self.assertEqual(self.bot.messages, [])

        snapshot = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)
        self.assertEqual(snapshot["fields"]["status"], "hello")

        # Reappearing with the old value must stay silent.
        self.vk.profile = {"first_name": "Ann", "status": "hello"}
        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        self.assertEqual(self.bot.messages, [])

    async def test_reappearing_hidden_field_is_never_disclosed(self):
        tracked = await self._track()
        await self._baseline(tracked, {"first_name": "Ann", "status": "private"})

        self.vk.profile = {"first_name": "Ann"}
        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        snapshot = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)
        self.assertIn("status", snapshot["hidden"])

        # Even a different value must not be announced on reappearance.
        self.vk.profile = {"first_name": "Ann", "status": "now public"}
        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        self.assertEqual(self.bot.messages, [])
        snapshot = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)
        self.assertEqual(snapshot["fields"]["status"], "now public")
        self.assertNotIn("status", snapshot["hidden"])

    async def test_profile_response_for_another_user_is_ignored(self):
        tracked = await self._track()
        await self._baseline(tracked, {"first_name": "Ann", "status": "hello"})
        before = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)

        # A failed/mismatched client response is None; the baseline stays.
        self.vk.get_user_profile = lambda _user_id: None
        await self.monitor._check_vk_for_user(self.OWNER, tracked)

        self.assertEqual(self.bot.messages, [])
        self.assertEqual(
            await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID), before
        )

    async def test_failed_or_incomplete_profile_request_keeps_snapshot(self):
        tracked = await self._track()
        await self._baseline(tracked, {"first_name": "Ann", "status": "hello"})
        before = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)

        self.vk.profile = None
        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        self.assertEqual(self.bot.messages, [])
        self.assertEqual(
            await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID), before
        )

        self.vk.profile = {}
        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        self.assertEqual(self.bot.messages, [])
        self.assertEqual(
            await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID), before
        )

    async def test_failed_profile_delivery_does_not_advance_snapshot(self):
        tracked = await self._track()
        await self._baseline(tracked, {"first_name": "Ann", "status": "hello"})

        self.vk.profile = {"first_name": "Ann", "status": "new status"}
        self.bot.fail_messages = 1
        await self.monitor._check_vk_for_user(self.OWNER, tracked)

        snapshot = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)
        self.assertEqual(snapshot["fields"]["status"], "hello")

        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        self.assertEqual(len(self.bot.messages), 1)
        self.assertIn("new status", self.bot.messages[0][1])
        snapshot = await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)
        self.assertEqual(snapshot["fields"]["status"], "new status")

    async def test_profile_baseline_is_per_tracked_subscriber(self):
        tracked = await self._track()
        await self._baseline(tracked, {"status": "one"})

        other = 222
        Config.BOT_OWNER_ID = other
        await self.db.upsert_user(other)
        await self.db.add_tracked_user(other, self.VK_ID, "user")
        other_tracked = (await self.db.get_tracked_users(other))[0]

        self.vk.profile = {"status": "two"}
        await self.monitor._check_vk_for_user(other, other_tracked)
        self.assertEqual(self.bot.messages, [])
        self.assertEqual(
            (await self.db.get_vk_profile_snapshot(other, self.VK_ID))["fields"]["status"],
            "two",
        )
        self.assertEqual(
            (await self.db.get_vk_profile_snapshot(self.OWNER, self.VK_ID))["fields"]["status"],
            "one",
        )

    async def test_readding_user_restarts_silent_baseline(self):
        tracked = await self._track()
        await self._baseline(tracked, {"status": "hello"})
        await self.db.remove_tracked_user(self.OWNER, self.VK_ID)
        await self.db.add_tracked_user(self.OWNER, self.VK_ID, "user")
        new_tracked = (await self.db.get_tracked_users(self.OWNER))[0]
        self.assertNotEqual(new_tracked["id"], tracked["id"])

        self.vk.profile = {"status": "after re-add"}
        await self.monitor._check_vk_for_user(self.OWNER, new_tracked)
        self.assertEqual(self.bot.messages, [])

    async def test_profile_snapshot_survives_reconnect(self):
        path = Path(self._tmp.name) / "persist.db"
        db = Database(str(path))
        await db.connect()
        try:
            await db.upsert_user(self.OWNER)
            await db.add_tracked_user(self.OWNER, self.VK_ID, "user")
            tracked = (await db.get_tracked_users(self.OWNER))[0]
            await db.set_vk_profile_snapshot(
                tracked["id"], self.OWNER, self.VK_ID,
                {"first_name": "Ann", "status": "hello"}, ["screen_name"],
            )
        finally:
            await db.close()

        db = Database(str(path))
        await db.connect()
        try:
            snapshot = await db.get_vk_profile_snapshot(self.OWNER, self.VK_ID)
            self.assertEqual(snapshot["fields"]["status"], "hello")
            self.assertEqual(snapshot["hidden"], ["screen_name"])
        finally:
            await db.close()

    # ------------------------------------------------------------------
    # Story audience labels on every dispatch branch
    # ------------------------------------------------------------------

    def _story(self, **overrides) -> dict:
        story = {
            "id": "1",
            "owner_id": self.VK_ID,
            "type": "text",
            "media_url": "",
            "date": 1700000000,
            "replies": 2,
            "audience": "unknown",
        }
        story.update(overrides)
        return story

    async def _assert_unknown_label(self, story: dict) -> None:
        sent = await self.monitor._send_vk_story(self.OWNER, "user", story)
        self.assertTrue(sent)
        captions = (
            [text for _chat, text in self.bot.messages]
            + [caption for _chat, _media, caption in self.bot.photos]
            + [caption for _chat, _media, caption in self.bot.videos]
        )
        self.assertTrue(captions)
        self.assertIn("неизвестно", captions[-1].lower())

    async def test_story_text_only_label_unknown(self):
        await self._assert_unknown_label(self._story(type="text"))

    async def test_story_photo_file_label_unknown(self):
        path = Path(self._tmp.name) / "photo.jpg"
        path.write_bytes(b"x")
        self.downloader.path = path
        await self._assert_unknown_label(
            self._story(type="photo", media_url="https://example.test/p.jpg")
        )
        self.assertEqual(len(self.bot.photos), 1)

    async def test_story_photo_url_fallback_label_unknown(self):
        self.downloader.path = None
        await self._assert_unknown_label(
            self._story(type="photo", media_url="https://example.test/p.jpg")
        )
        self.assertEqual(len(self.bot.photos), 1)

    async def test_story_video_file_label_unknown(self):
        path = Path(self._tmp.name) / "video.mp4"
        path.write_bytes(b"x")
        self.downloader.path = path
        await self._assert_unknown_label(
            self._story(type="video", media_url="https://example.test/v.mp4")
        )
        self.assertEqual(len(self.bot.videos), 1)

    async def test_story_video_link_fallback_label_unknown(self):
        self.downloader.path = None
        await self._assert_unknown_label(
            self._story(type="video", media_url="https://example.test/v.mp4")
        )
        self.assertEqual(len(self.bot.messages), 1)

    async def test_authoritative_audience_values_are_mapped(self):
        for value, expected in (("public", "публичная"), ("friends", "только друзья")):
            with self.subTest(value=value):
                sent = await self.monitor._send_vk_story(
                    self.OWNER, "user", self._story(type="text", audience=value)
                )
                self.assertTrue(sent)
                self.assertIn(expected, self.bot.messages[-1][1].lower())

    async def test_story_username_is_html_escaped(self):
        await self.monitor._send_vk_story(self.OWNER, "<b>bad</b>", self._story())
        text = self.bot.messages[-1][1]
        self.assertNotIn("<b>bad</b>", text)
        self.assertIn("&lt;b&gt;bad&lt;/b&gt;", text)

    # ------------------------------------------------------------------
    # Owner gating, no-token behaviour, duplicate prevention
    # ------------------------------------------------------------------

    async def test_non_owner_never_reads_vk_or_receives_anything(self):
        tracked = await self._track()
        await self.monitor._check_vk_for_user(222, tracked)
        self.assertEqual(self.vk.profile_calls, 0)
        self.assertEqual(self.vk.story_calls, 0)
        self.assertEqual(self.vk.wall_calls, 0)
        self.assertEqual(self.wall_calls, [])
        self.assertEqual(self.bot.messages, [])

    async def test_owner_zero_fails_closed(self):
        Config.BOT_OWNER_ID = 0
        tracked = await self._track()
        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        self.assertEqual(self.vk.profile_calls, 0)
        self.assertEqual(self.vk.story_calls, 0)
        self.assertEqual(self.bot.messages, [])

    async def test_no_vk_token_skips_vk_but_keeps_tiktok(self):
        await self.db.upsert_user(self.OWNER)
        await self.db.add_tracked_user(self.OWNER, self.VK_ID, "user")
        await self.db.add_tracked_tiktok(self.OWNER, "tt-user")
        self.vk.token = ""

        await self.monitor.check_vk_stories()
        await self.monitor.check_tiktok()

        self.assertEqual(self.vk.profile_calls, 0)
        self.assertEqual(self.vk.story_calls, 0)
        self.assertEqual(self.vk.wall_calls, 0)
        self.assertEqual(self.tiktok.calls, 1)

    async def test_concurrent_checks_deliver_a_story_once(self):
        tracked = await self._track()
        self.vk.stories = [self._story()]
        self.bot.delay = 0.05

        await asyncio.gather(
            self.monitor._check_vk_for_user(self.OWNER, tracked),
            self.monitor._check_vk_for_user(self.OWNER, tracked),
        )

        story_messages = [text for _chat, text in self.bot.messages if "Новая история" in text]
        self.assertEqual(len(story_messages), 1)

    async def test_failed_story_delivery_is_retried_and_not_marked_viewed(self):
        tracked = await self._track()
        self.vk.stories = [self._story()]

        self.bot.fail_messages = 1
        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        self.assertFalse(
            await self.db.has_viewed_story(self.OWNER, self.VK_ID, "1")
        )

        await self.monitor._check_vk_for_user(self.OWNER, tracked)
        self.assertEqual(
            len([text for _chat, text in self.bot.messages if "Новая история" in text]),
            1,
        )
        self.assertTrue(
            await self.db.has_viewed_story(self.OWNER, self.VK_ID, "1")
        )

    # ------------------------------------------------------------------
    # Runtime settings reload
    # ------------------------------------------------------------------

    async def test_reload_uses_database_then_config_fallbacks(self):
        self.monitor.scheduler = FakeScheduler(running=False)
        await self.db.set_vk_token("db-token")
        await self.db.set_vk_interval_minutes(42)

        await self.monitor.reload_vk_settings()
        self.assertEqual(self.monitor.vk_client.token, "db-token")
        self.assertEqual(self.monitor._vk_interval, 42)
        self.assertEqual(self.monitor.scheduler.reschedules, [])

        await self.db.set_vk_token(None)
        await self.db.set_vk_interval_minutes(None)
        Config.VK_API_TOKEN = "config-token"
        Config.VK_MONITOR_INTERVAL = 17
        await self.monitor.reload_vk_settings()
        self.assertEqual(self.monitor.vk_client.token, "config-token")
        self.assertEqual(self.monitor._vk_interval, 17)

    async def test_reload_reschedules_only_when_scheduler_running(self):
        scheduler = FakeScheduler(running=True)
        self.monitor.scheduler = scheduler
        await self.db.set_vk_interval_minutes(33)

        await self.monitor.reload_vk_settings()

        self.assertEqual(
            scheduler.reschedules,
            [("vk_stories", {"trigger": "interval", "minutes": 33})],
        )

    async def test_reload_never_logs_token(self):
        await self.db.set_vk_token("super-secret-vk-token")
        self.monitor.scheduler = FakeScheduler(running=False)
        with self.assertLogs("core.monitor", level="DEBUG") as captured:
            await self.monitor.reload_vk_settings()
        self.assertNotIn("super-secret-vk-token", "\n".join(captured.output))

    async def test_monitor_exposes_vk_alias_with_token(self):
        self.assertIs(self.monitor.vk, self.monitor.vk_client)


class FakeResponse:
    def __init__(self, payload, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, response=None, error: Exception | None = None):
        self.response = response
        self.error = error
        self.calls: list[tuple] = []

    def post(self, url, data=None, timeout=None, allow_redirects=True):
        self.calls.append((url, data, timeout, allow_redirects))
        if self.error is not None:
            raise self.error
        return self.response


class VKClientTestCase(unittest.IsolatedAsyncioTestCase):
    def _client(self, payload=None, error=None) -> tuple[VKClient, FakeSession]:
        client = VKClient(token="secret-token")
        session = FakeSession(FakeResponse(payload), error)
        client.session = session
        return client, session

    def test_get_user_profile_keeps_only_present_safe_fields(self):
        client, _ = self._client({
            "response": [{
                "id": 1,
                "first_name": "A",
                "last_name": "",
                "status": "hi",
                "photo_200": "https://example.test/a.jpg",
                "personal": {"religion": "x"},
            }],
        })

        self.assertEqual(
            client.get_user_profile(1),
            {"first_name": "A", "last_name": "", "status": "hi"},
        )

    def test_get_user_profile_returns_none_on_error_or_empty(self):
        client, _ = self._client({"error": {"error_code": 15, "error_msg": "denied"}})
        self.assertIsNone(client.get_user_profile(1))

        client, _ = self._client({"response": []})
        self.assertIsNone(client.get_user_profile(1))

        client, _ = self._client({"response": [{"id": 1}]})
        self.assertIsNone(client.get_user_profile(1))

    def test_get_user_profile_accepts_partial_hidden_fields(self):
        # A single visible field is complete data with hidden optional
        # fields, not an incomplete request.
        client, _ = self._client({"response": [{"first_name": "A"}]})
        self.assertEqual(client.get_user_profile(1), {"first_name": "A"})

    def test_get_user_profile_rejects_mismatched_identity(self):
        client, _ = self._client({"response": [{"id": 999, "first_name": "A"}]})
        self.assertIsNone(client.get_user_profile(1))

    def test_get_wall_posts_returns_none_for_all_foreign_page(self):
        client, _ = self._client({
            "response": {"count": 1, "items": [{"id": 11, "owner_id": 999}]},
        })
        self.assertIsNone(client.get_wall_posts(1))

    def test_get_wall_posts_accepts_genuinely_empty_wall(self):
        client, _ = self._client({"response": {"count": 0, "items": []}})
        self.assertEqual(client.get_wall_posts(1), [])

    def test_get_stories_labels_audience_unknown_without_authoritative_metadata(self):
        client, _ = self._client({
            "response": {
                "items": [{
                    "id": 7,
                    "owner_id": 1,
                    "type": "photo",
                    "date": 1700000000,
                    "photo": {"sizes": [{"url": "https://example.test/p.jpg", "width": 1, "height": 1}]},
                }],
                "count": 1,
            },
        })

        stories = client.get_stories(1)
        self.assertEqual(len(stories), 1)
        self.assertEqual(stories[0]["audience"], "unknown")

    def test_get_wall_posts_returns_none_on_error(self):
        client, _ = self._client({"error": {"error_code": 15, "error_msg": "denied"}})
        self.assertIsNone(client.get_wall_posts(1))

    def test_get_wall_posts_filters_owner_and_keeps_safe_fields(self):
        client, session = self._client({
            "response": {
                "count": 2,
                "items": [
                    {"id": 10, "owner_id": 1, "text": "one", "date": 1700000000,
                     "attachments": [{"type": "photo"}]},
                    {"id": 11, "owner_id": 999, "text": "other"},
                ],
            },
        })

        posts = client.get_wall_posts(1)
        self.assertEqual(posts, [{"id": 10, "owner_id": 1, "text": "one", "date": 1700000000}])
        _url, params, _timeout, allow_redirects = session.calls[0]
        self.assertEqual(params["owner_id"], "1")
        self.assertEqual(params["filter"], "owner")
        self.assertEqual(params["count"], 50)
        self.assertFalse(allow_redirects)

    def test_token_rotation_does_not_log_the_old_token(self):
        import requests

        client, _ = self._client(
            error=requests.RequestException(
                "failed https://api.vk.com/method/users.get?access_token=old-token old-token"
            )
        )
        client.token = "old-token"

        def _rotate(*_args, **_kwargs):
            # Simulate reload rotating the token while the request is in
            # flight; the request itself used "old-token".
            client.token = "new-token"
            raise requests.RequestException("old-token leaked?")

        client.session.post = _rotate
        with mock.patch("core.vk_client.time.sleep"):
            with self.assertLogs("core.vk_client", level="DEBUG") as captured:
                self.assertIsNone(client._call("users.get", {}, retries=1))
        output = "\n".join(captured.output)
        self.assertNotIn("old-token", output)
        self.assertNotIn("new-token", output)

    def test_api_error_message_is_not_logged(self):
        client, _ = self._client({
            "error": {
                "error_code": 15,
                "error_msg": "token secret-token is invalid",
            },
        })
        with self.assertLogs("core.vk_client", level="DEBUG") as captured:
            self.assertIsNone(client._call("users.get", {}, retries=1))
        output = "\n".join(captured.output)
        self.assertNotIn("secret-token", output)
        self.assertIn("15", output)

    def test_profile_requests_about_and_activities(self):
        client, session = self._client({"response": [{"id": 1, "first_name": "A"}]})
        client.get_user_profile(1)
        _url, params, _timeout, _redirects = session.calls[0]
        fields = params["fields"].split(",")
        self.assertIn("about", fields)
        self.assertIn("activities", fields)
        self.assertNotIn("contacts", fields)
        self.assertNotIn("personal", fields)

    def test_token_is_not_logged_from_request_exceptions(self):
        import requests

        client, _ = self._client(
            error=requests.RequestException(
                "failed https://api.vk.com/method/users.get?access_token=secret-token secret-token"
            )
        )
        with mock.patch("core.vk_client.time.sleep"):
            with self.assertLogs("core.vk_client", level="DEBUG") as captured:
                self.assertIsNone(client._call("users.get", {}, retries=1))
        output = "\n".join(captured.output)
        self.assertNotIn("secret-token", output)

    def test_request_without_token_is_skipped(self):
        client, session = self._client({"response": [{"id": 1}]})
        client.token = ""
        self.assertIsNone(client._call("users.get", {}))
        self.assertEqual(session.calls, [])

    def test_token_is_sent_in_body_not_url(self):
        client, session = self._client({"response": []})
        client.get_user_profile(1)
        url, params, _timeout, _redirects = session.calls[0]
        self.assertNotIn("secret-token", url)
        self.assertEqual(params["access_token"], "secret-token")


if __name__ == "__main__":
    unittest.main(verbosity=2)
