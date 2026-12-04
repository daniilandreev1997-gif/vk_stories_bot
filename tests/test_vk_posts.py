from unittest.mock import AsyncMock, Mock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
import pytest

from core.config import Config
from core.database import Database


def post(post_id, text="", owner_id=89):
    return {"id": post_id, "text": text, "owner_id": owner_id}


@pytest.mark.asyncio
async def test_wall_starts_silently_and_retries_failed_delivery(tmp_path, monkeypatch):
    from core.vk_posts import check_vk_posts

    monkeypatch.setattr(Config, "BOT_OWNER_ID", 123)
    path = tmp_path / "data" / "bot.db"
    db = Database(path)
    await db.connect()
    bot = Mock(send_message=AsyncMock())
    vk = Mock(get_wall_posts=Mock(side_effect=[
        [post(5), post(44, owner_id=90)],
        [post(8), post(5), post(7, "<tag>")],
        [post(8), post(5), post(7, "<tag>")],
        [post(3) | {"is_pinned": 1}, post(8), post(7)],
    ]))
    try:
        await db.add_tracked_user(123, 89, "<name>")
        tracked, = await db.get_tracked_users(123)
        await check_vk_posts(bot, db, vk, 123, tracked)
        bot.send_message.assert_not_awaited()

        bot.send_message.side_effect = RuntimeError("delivery failed")
        await check_vk_posts(bot, db, vk, 123, tracked)
        assert bot.send_message.await_count == 1
        failed_text = bot.send_message.await_args.kwargs["text"]
        assert "wall89_7" in failed_text
        assert "&lt;name&gt;" in failed_text and "&lt;tag&gt;" in failed_text
    finally:
        await db.close()

    db = Database(path)
    await db.connect()
    try:
        bot.send_message.reset_mock(side_effect=True)
        await check_vk_posts(bot, db, vk, 123, tracked)
        await check_vk_posts(bot, db, vk, 123, tracked)
        first, second = bot.send_message.await_args_list
        assert "wall89_7" in first.kwargs["text"]
        assert "wall89_8" in second.kwargs["text"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_wall_ignores_non_owner_and_resets_after_readd(tmp_path, monkeypatch):
    from core.vk_posts import check_vk_posts

    monkeypatch.setattr(Config, "BOT_OWNER_ID", 123)
    db = Database(tmp_path / "bot.db")
    await db.connect()
    bot = Mock(send_message=AsyncMock())
    vk = Mock(get_wall_posts=Mock(side_effect=[
        None, [post(50, owner_id=90)], [], [post(1)], [post(2)],
    ]))
    try:
        await db.add_tracked_user(999, 89, "Non-owner")
        tracked, = await db.get_tracked_users(999)
        await check_vk_posts(bot, db, vk, 999, tracked)
        vk.get_wall_posts.assert_not_called()

        await db.add_tracked_user(123, 89, "Owner")
        tracked, = await db.get_tracked_users(123)
        await check_vk_posts(bot, db, vk, 123, tracked)
        await check_vk_posts(bot, db, vk, 123, tracked)
        assert await db.get_vk_wall_position(tracked["id"]) is None
        await check_vk_posts(bot, db, vk, 123, tracked)
        bot.send_message.assert_not_awaited()
        await check_vk_posts(bot, db, vk, 123, tracked)
        bot.send_message.assert_awaited_once()

        await db.remove_tracked_user(123, 89)
        await db.add_tracked_user(123, 89, "Owner")
        tracked, = await db.get_tracked_users(123)
        await check_vk_posts(bot, db, vk, 123, tracked)
        bot.send_message.assert_awaited_once()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_wall_rejected_preview_falls_back_to_plain_link(tmp_path, monkeypatch):
    from core.vk_posts import check_vk_posts

    monkeypatch.setattr(Config, "BOT_OWNER_ID", 123)
    db = Database(tmp_path / "bot.db")
    await db.connect()
    bot = Mock(send_message=AsyncMock(side_effect=[
        TelegramBadRequest(SendMessage(chat_id=123, text="test"), "bad preview"),
        None,
        None,
    ]))
    vk = Mock(get_wall_posts=Mock(side_effect=[[], [post(1, "Preview"), post(2)]]))
    try:
        await db.add_tracked_user(123, 89, "Owner")
        tracked, = await db.get_tracked_users(123)
        await check_vk_posts(bot, db, vk, 123, tracked)
        await check_vk_posts(bot, db, vk, 123, tracked)

        first, fallback, second = bot.send_message.await_args_list
        assert "Preview" in first.kwargs["text"]
        assert fallback.kwargs["text"] == "Новая запись ВК — https://vk.com/wall89_1"
        assert fallback.kwargs["parse_mode"] is None
        assert "wall89_2" in second.kwargs["text"]
    finally:
        await db.close()
