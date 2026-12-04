"""Клиент для работы с API ВКонтакте (истории и профили)."""
import logging
import time
from typing import Optional

import requests

from core.config import Config

logger = logging.getLogger(__name__)

API_URL = "https://api.vk.com/method/"
API_VERSION = "5.131"

# Only these profile fields are read, stored, and reported. Anything else
# (personal data, contacts, photos) is never requested or persisted.
PROFILE_FIELDS = (
    "first_name",
    "last_name",
    "screen_name",
    "status",
    "about",
    "activities",
)

# Wall posts only need the text preview plus identifiers.
WALL_POST_FIELDS = ("id", "owner_id", "text", "date")


class VKClient:
    """Обёртка над VK API. Синхронная, но лёгкая (вызывается в executor)."""

    def __init__(self, token: Optional[str] = None):
        self.token = (token or Config.VK_API_TOKEN or "").strip()
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "VKStoriesBot/1.0",
        })

    def _call(self, method: str, params: dict, retries: int = 3) -> Optional[dict]:
        """Выполнить запрос к VK API с обработкой rate limit.

        Without a token nothing is sent: HTTP libraries may put request data
        into exception messages, so skipping avoids accidental disclosure too.
        """
        if not self.token:
            logger.debug("VK API %s skipped: no token configured", method)
            return None

        # Capture the token used for *this* request: reload may rotate
        # ``self.token`` while the request is in flight, and redaction must
        # cover the token that actually went out.
        request_token = self.token
        params.update({
            "access_token": request_token,
            "v": API_VERSION,
        })
        for attempt in range(retries):
            try:
                resp = self.session.post(
                    API_URL + method, data=params, timeout=20, allow_redirects=False
                )
                resp.raise_for_status()
                data = resp.json()

                if "error" in data:
                    error = data["error"]
                    code = error.get("error_code")
                    # 6 — Too many requests; 9 — Flood control
                    if code in (6, 9) and attempt < retries - 1:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    # Log only the numeric code: API/exception text can echo
                    # request parameters and must never reach logs.
                    logger.warning("VK API %s error %s", method, code)
                    return None
                return data.get("response")
            except (requests.RequestException, ValueError) as exc:
                logger.debug(
                    "VK API %s попытка %d: %s", method, attempt + 1, type(exc).__name__,
                )
                time.sleep(1)
        return None

    # ---------- Пользователи ----------

    def get_user_info(self, user_id) -> Optional[dict]:
        """Получить информацию о пользователе ВК."""
        response = self._call("users.get", {
            "user_ids": str(user_id),
            "fields": "photo_200,first_name,last_name,screen_name,is_closed,can_access_closed",
        })
        if response:
            return response[0]
        return None

    def get_user_profile(self, user_id) -> Optional[dict]:
        """Read a stable, privacy-safe profile subset for change tracking.

        Returns ``None`` when the request failed or returned no usable fields.
        A present key with an empty value is meaningful (the field was cleared);
        an absent key means "unknown" (hidden by privacy) and is not a change.
        """
        response = self._call("users.get", {
            "user_ids": str(user_id),
            "fields": ",".join(PROFILE_FIELDS),
        })
        if not response or not isinstance(response, list):
            return None
        user = response[0]
        if not isinstance(user, dict):
            return None
        # If VK echoes the id, it must be the user we asked about.
        if "id" in user and str(user["id"]) != str(user_id):
            return None

        profile = {
            key: str(user[key])[:300]
            for key in PROFILE_FIELDS
            if key in user and user[key] is not None
        }
        # Nothing observable came back (privacy/deleted): do not disturb the
        # baseline with an empty snapshot.
        if not profile:
            return None
        return profile

    def resolve_username(self, screen_name: str) -> Optional[int]:
        """Получить ID пользователя по короткому имени/нику."""
        screen_name = screen_name.strip().lstrip("@")
        if screen_name.isdigit():
            return int(screen_name)
        try:
            response = self._call("utils.resolveScreenName", {"screen_name": screen_name})
        except Exception:  # noqa: BLE001
            return None
        if response and response.get("type") == "user":
            return response.get("object_id")
        return None

    # ---------- Истории ----------

    def get_stories(self, user_id: int) -> list[dict]:
        """Получить активные истории пользователя ВК.

        Использует stories.get с owner_id. Важно: VK API 5.131 возвращает
        ответ в виде «папок» (item: {id: hash, type: stories, name: автор,
        stories: [...]}) — реальные истории лежат во вложенном массиве.

        owner_id — единственный легитимный параметр (owner_ids с «s» VK
        игнорирует и возвращает ленту токен-аккаунта). Если целевой
        пользователь закрыл истории (приватность «друзья»), VK вернёт 0
        папок — тогда истории просто недоступны, и это не чинится кодом.
        """
        response = self._call("stories.get", {
            "owner_id": str(user_id),
            "count": 50,
            "extended": 0,
        })
        stories: list[dict] = []
        if not response:
            return stories

        items = response.get("items") or []
        seen: set = set()
        for item in items:
            # Папка может содержать реальные истории во вложенном массиве
            nested = item.get("stories") or []
            candidates = nested if nested else [item]
            for story in candidates:
                owner = story.get("owner_id", 0)
                # Only the exact requested owner: a negative community id is
                # a different owner from a positive user id. Stories from the
                # token account's feed are never forwarded.
                if owner != user_id:
                    continue
                story_id = story.get("id")
                if story_id is None:
                    continue
                # Hidden/deleted/expired stories are not deliverable content.
                if story.get("can_see") == 0 or story.get("deleted") or story.get("expired"):
                    continue
                # Дедупликация по (owner_id, story_id) — в ленте папка
                # может дублировать историю
                key = (owner, story_id)
                if key in seen:
                    continue
                seen.add(key)

                media_url = self._extract_story_media(story)

                stories.append({
                    "id": str(story_id),
                    "owner_id": owner,
                    "type": story.get("type", ""),
                    "media_url": media_url,
                    "date": story.get("date"),
                    "expires_at": story.get("expires_at"),
                    "replies": (story.get("replies") or {}).get("count", 0),
                    "shared_repost": bool(story.get("can_share")),
                    "attachments": story.get("attachments") or [],
                    "audience": self._extract_story_audience(story),
                })

        if not stories and items:
            logger.warning(
                "Истории пользователя %d недоступны токену: "
                "VK вернул %d чужих папок (owner_id проигнорирован) — "
                "приватность историй не позволяет их видеть без дружбы.",
                user_id, len(items),
            )
        return stories

    @staticmethod
    def _extract_story_audience(_story: dict) -> str:
        """Return the story audience only from authoritative API metadata.

        VK's documented read schema exposes no public/friends audience field
        for stories. Access keys, ``can_see`` flags and profile privacy do not
        prove who the story was shared with, so the honest answer is unknown.
        """
        return "unknown"

    # ---------- Стена ----------

    def get_wall_posts(self, user_id: int) -> Optional[list[dict]]:
        """Read up to 50 owner wall posts, or ``None`` on any API failure."""
        response = self._call("wall.get", {
            "owner_id": str(user_id),
            "filter": "owner",
            "count": 50,
        })
        if not response or not isinstance(response, dict):
            return None

        items = response.get("items")
        if not isinstance(items, list):
            return None

        posts: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("owner_id") != user_id:
                continue
            post_id = item.get("id")
            if type(post_id) is not int or post_id <= 0:
                continue
            post = {key: item[key] for key in WALL_POST_FIELDS if key in item}
            posts.append(post)

        # A non-empty page with zero owner posts means we cannot tell an
        # empty wall from a malformed/foreign response. Returning [] would
        # look like "empty wall" and seed a fake baseline; report failure.
        if items and not posts:
            return None
        return posts

    @staticmethod
    def _extract_story_media(story: dict) -> str:
        """Извлечь URL медиа из объекта истории."""
        # Фото в разных версиях API
        photo = story.get("photo") or {}
        # Видео
        video = story.get("video") or {}

        if video:
            url = video.get("mp4_240") or video.get("mp4_360") or video.get("mp4_480")
            if url:
                return url
            player = video.get("player")
            if player:
                return player
            files = video.get("files") or {}
            for quality in ("mp4_720", "mp4_480", "mp4_360", "mp4_240"):
                if files.get(quality):
                    return files[quality]
            return ""

        if photo:
            # size list: [{url, width, height, type}]
            sizes = photo.get("sizes") or []
            if sizes:
                # Берём самое большое доступное фото
                best = max(sizes, key=lambda s: s.get("height", 0) * s.get("width", 0))
                return best.get("url", "")
            return photo.get("photo_2560") or photo.get("photo_1280") or photo.get("photo_807", "")

        return ""
