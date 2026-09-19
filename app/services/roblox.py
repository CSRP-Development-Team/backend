import logging
import re
from typing import Any

import httpx

from app import config
from app.core.cache import TtlCache
from app.services.http import client

logger = logging.getLogger(__name__)

_users: TtlCache[dict] = TtlCache(ttl=3600)
_thumbnails: TtlCache[str] = TtlCache(ttl=1800)

USERS_API = "https://users.roblox.com"
THUMBNAILS_API = "https://thumbnails.roblox.com"
FRIENDS_API = "https://friends.roblox.com"


def _headers() -> dict[str, str]:
    if not config.ROBLOX_COOKIE:
        return {}
    return {"Cookie": f".ROBLOSECURITY={config.ROBLOX_COOKIE}"}


async def _request(method: str, url: str, **kwargs) -> Any:
    try:
        response = await client("roblox").request(method, url, headers=_headers(), **kwargs)
    except httpx.HTTPError as exc:
        logger.warning("roblox %s %s failed: %s", method, url, exc)
        return None
    if response.status_code >= 400:
        logger.warning("roblox %s %s responded %s", method, url, response.status_code)
        return None
    try:
        return response.json()
    except ValueError:
        return None


async def get_user(user_id: str | int) -> dict | None:
    return await _users.fetch(
        f"id:{user_id}", lambda: _request("GET", f"{USERS_API}/v1/users/{user_id}")
    )


async def get_user_by_username(username: str) -> dict | None:
    async def load() -> dict | None:
        body = await _request(
            "POST",
            f"{USERS_API}/v1/usernames/users",
            json={"usernames": [username], "excludeBannedUsers": False},
        )
        entries = (body or {}).get("data") or []
        if not entries:
            return None
        return await get_user(entries[0]["id"])

    return await _users.fetch(f"name:{username.lower()}", load)


async def search_users(query: str, limit: int = 10) -> list[dict]:
    body = await _request(
        "GET", f"{USERS_API}/v1/users/search", params={"keyword": query, "limit": limit}
    )
    return (body or {}).get("data") or []


async def thumbnails(user_ids: list[int]) -> dict[str, str]:
    found: dict[str, str] = {}
    missing: list[int] = []

    for user_id in user_ids:
        cached = _thumbnails.get(str(user_id))
        if cached is not None:
            found[str(user_id)] = cached
        else:
            missing.append(user_id)

    for index in range(0, len(missing), 100):
        chunk = missing[index : index + 100]
        body = await _request(
            "GET",
            f"{THUMBNAILS_API}/v1/users/avatar-headshot",
            params={
                "userIds": ",".join(str(entry) for entry in chunk),
                "size": "150x150",
                "format": "Png",
                "isCircular": "false",
            },
        )
        for entry in (body or {}).get("data") or []:
            user_id = str(entry.get("targetId", ""))
            url = entry.get("imageUrl") or ""
            if user_id and url:
                _thumbnails.set(user_id, url)
                found[user_id] = url

    return found


async def friend_counts(user_id: str | int) -> dict[str, int]:
    counts = {"count": 0, "followers": 0, "following": 0}

    friends = await _request("GET", f"{FRIENDS_API}/v1/users/{user_id}/friends/count")
    followers = await _request("GET", f"{FRIENDS_API}/v1/users/{user_id}/followers/count")
    following = await _request("GET", f"{FRIENDS_API}/v1/users/{user_id}/followings/count")

    counts["count"] = int((friends or {}).get("count", 0))
    counts["followers"] = int((followers or {}).get("count", 0))
    counts["following"] = int((following or {}).get("count", 0))
    return counts


ROBLOX_USERNAME = re.compile(r"^[A-Za-z0-9_]{3,20}$")


def _nickname_candidates(member: dict) -> list[str]:
    """Roblox usernames worth trying from a member's Discord nickname.

    Most nicknames here are the bare username, but on duty they can carry a
    callsign and rank in front, as in `LA-12 | SGT | RobloxUsername`, where the
    username is the last segment. Middle segments are never tried on their own:
    `SGT` could well be somebody else's real account.
    """
    user = member.get("user") or {}
    display = member.get("nick") or user.get("global_name") or user.get("username") or ""

    names: list[str] = []
    for segment in (display, display.rsplit("|", 1)[-1]):
        cleaned = segment.strip()
        if ROBLOX_USERNAME.match(cleaned) and cleaned not in names:
            names.append(cleaned)
    return names


async def name_for_discord(guild_id: str, discord_id: str) -> str:
    """The Roblox username behind a Discord member, or an empty string.

    In game commands name people by their Roblox username, so anything the
    panel runs on behalf of a staff member has to resolve them first. The link
    they made through the dashboard is authoritative; failing that their
    nickname is used, which is the convention on these servers.
    """
    from app.core import db
    from app.services import discord

    if db.available():
        document = await db.oauth2_col().find_one(
            {"discord_id": {"$in": [str(discord_id), int(discord_id)]}}
        )
        if document and document.get("roblox_id"):
            profile = await get_user(document["roblox_id"])
            name = (profile or {}).get("name")
            if name:
                return str(name)

    member = await discord.get_member(str(guild_id), str(discord_id))
    if not member:
        return ""

    for candidate in _nickname_candidates(member):
        profile = await get_user_by_username(candidate)
        if profile and profile.get("name"):
            return str(profile["name"])

    return ""
