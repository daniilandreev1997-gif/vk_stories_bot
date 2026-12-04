"""Poll recent VK wall posts and notify the configured owner."""

import asyncio
from html import escape
import logging

from aiogram.exceptions import TelegramBadRequest

from core.config import Config

logger = logging.getLogger(__name__)


async def check_vk_posts(bot, db, vk_client, tg_user_id: int, tracked: dict) -> None:
    if not Config.BOT_OWNER_ID or tg_user_id != Config.BOT_OWNER_ID:
        return
    if tracked.get("tg_user_id") != tg_user_id:
        return

    tracked_id = tracked["id"]
    vk_id = tracked["vk_user_id"]
    posts = await asyncio.to_thread(vk_client.get_wall_posts, vk_id)
    if posts is None:
        return
    by_id = {
        post["id"]: post for post in posts
        if isinstance(post, dict) and post.get("owner_id") == vk_id
        and type(post.get("id")) is int and post["id"] > 0
    }
    if posts and not by_id:
        return

    last_post_id = await db.get_vk_wall_position(tracked_id)
    if last_post_id is None:
        # Set the first baseline without replaying the user's existing wall.
        await db.set_vk_wall_position(tracked_id, max(by_id, default=0))
        return

    username = escape(str(tracked.get("vk_username") or vk_id)[:120])
    for post_id in sorted(post_id for post_id in by_id if post_id > last_post_id):
        url = f"https://vk.com/wall{vk_id}_{post_id}"
        text = by_id[post_id].get("text")
        preview = f"\n{escape(text[:400])}" if isinstance(text, str) and text else ""
        try:
            try:
                await bot.send_message(
                    chat_id=tg_user_id,
                    text=f'Новая запись ВК — <a href="{url}">{username}</a>{preview}',
                    disable_web_page_preview=True,
                )
            except TelegramBadRequest:
                await bot.send_message(
                    chat_id=tg_user_id, text=f"Новая запись ВК — {url}",
                    parse_mode=None, disable_web_page_preview=True,
                )
        except Exception as exc:
            logger.warning("VK wall delivery failed for %d/%d (%s)", vk_id, post_id, type(exc).__name__)
            return
        await db.set_vk_wall_position(tracked_id, post_id)
