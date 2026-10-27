import asyncio
import logging
from typing import Any

import httpx

from app import config
from app.core.cache import TtlCache
from app.services.http import client

logger = logging.getLogger(__name__)

_guild_cache: TtlCache[dict] = TtlCache(ttl=600)
_roles_cache: TtlCache[list[dict]] = TtlCache(ttl=600)
_channels_cache: TtlCache[list[dict]] = TtlCache(ttl=600)
_member_cache: TtlCache[dict] = TtlCache(ttl=120)
_members_cache: TtlCache[list[dict]] = TtlCache(ttl=300)
_user_cache: TtlCache[dict] = TtlCache(ttl=3600)
_bot_cache: TtlCache[dict] = TtlCache(ttl=1800)
_bot_guilds: TtlCache[list[str]] = TtlCache(ttl=300)


USER_AGENT = "DiscordBot (https://github.com/ERM-Systems/ERM, 1.0)"


def _client() -> httpx.AsyncClient:
    return client("discord", base_url=config.DISCORD_API, headers={"User-Agent": USER_AGENT})


def _bot_headers() -> dict[str, str]:
    return {"Authorization": f"Bot {config.DISCORD_BOT_TOKEN}"}


def configured() -> bool:
    return bool(config.DISCORD_BOT_TOKEN)


def avatar_url(user_id: str, avatar: str | None) -> str:
    if not avatar:
        return default_avatar(user_id)
    if avatar.startswith("http"):
        return avatar
    extension = "gif" if avatar.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar}.{extension}?size=128"


def default_avatar(user_id: str) -> str:
    try:
        index = (int(user_id) >> 22) % 6
    except (TypeError, ValueError):
        index = 0
    return f"https://cdn.discordapp.com/embed/avatars/{index}.png"


async def _get(path: str, **kwargs) -> Any:
    if not configured():
        return None
    try:
        response = await _client().get(path, headers=_bot_headers(), **kwargs)
    except httpx.HTTPError as exc:
        logger.warning("discord GET %s failed: %s", path, exc)
        return None

    if response.status_code == 429:
        logger.warning("discord GET %s rate limited", path)
        return None
    if response.status_code >= 400:
        logger.warning("discord GET %s responded %s", path, response.status_code)
        return None
    return response.json()


async def get_guild(guild_id: str) -> dict | None:
    return await _guild_cache.fetch(
        guild_id, lambda: _get(f"/guilds/{guild_id}", params={"with_counts": "true"})
    )


async def get_roles(guild_id: str) -> list[dict]:
    result = await _roles_cache.fetch(guild_id, lambda: _get(f"/guilds/{guild_id}/roles"))
    return result or []


async def get_channels(guild_id: str) -> list[dict]:
    result = await _channels_cache.fetch(guild_id, lambda: _get(f"/guilds/{guild_id}/channels"))
    return result or []


async def get_member(guild_id: str, user_id: str) -> dict | None:
    key = f"{guild_id}:{user_id}"
    return await _member_cache.fetch(
        key, lambda: _get(f"/guilds/{guild_id}/members/{user_id}")
    )


def forget_member(guild_id: str, user_id: str) -> None:
    _member_cache.delete(f"{guild_id}:{user_id}")


async def get_user(user_id: str) -> dict | None:
    return await _user_cache.fetch(user_id, lambda: _get_waiting(f"/users/{user_id}"))


async def search_members(guild_id: str, query: str, limit: int = 25) -> list[dict]:
    result = await _get(
        f"/guilds/{guild_id}/members/search", params={"query": query, "limit": limit}
    )
    return result or []


async def _get_waiting(path: str, params: dict | None = None) -> Any:
    """A GET that waits out a rate limit rather than failing.

    `_get` gives up on a 429, which is right for a single request answering a
    page view but wrong for a batch: partway through a member walk it throws
    away every page already fetched, and in a batch of profile lookups it
    silently drops whoever hit the limit.
    """
    for _ in range(3):
        if not configured():
            return None
        try:
            response = await _client().get(path, headers=_bot_headers(), params=params or {})
        except httpx.HTTPError as exc:
            logger.warning("discord GET %s failed: %s", path, exc)
            return None

        if response.status_code == 429:
            try:
                wait = float(response.json().get("retry_after", 1))
            except (ValueError, AttributeError):
                wait = 1.0
            await asyncio.sleep(min(max(wait, 0.5), 10))
            continue

        if response.status_code >= 400:
            logger.warning("discord GET %s responded %s", path, response.status_code)
            return None
        return response.json()

    logger.warning("discord GET %s still rate limited, giving up", path)
    return None


async def list_members(guild_id: str) -> list[dict]:
    """Every member of the guild.

    Discord returns members a thousand at a time in user id order, so a single
    request only ever sees the thousand oldest accounts. On a large server that
    is a small fraction of it, and anybody outside that slice silently read as
    unknown with no roles.

    Cached and single-flighted, because a walk of a large guild is a couple of
    dozen requests and several callers want it at once when a wave closes. A
    failed refresh keeps serving the previous list rather than an empty one.
    """
    key = str(guild_id)
    cached = _members_cache.get(key)
    if cached is not None:
        return cached

    async def load() -> list[dict] | None:
        members: list[dict] = []
        after = "0"
        while True:
            page = await _get_waiting(
                f"/guilds/{guild_id}/members", {"limit": 1000, "after": after}
            )
            if page is None:
                return None
            if not page:
                break
            members.extend(page)
            if len(page) < 1000:
                break
            after = str((page[-1].get("user") or {}).get("id", ""))
            if not after:
                break
        return members

    fetched = await _members_cache.dedupe(key, load)
    if fetched is None:
        return _members_cache.stale(key) or []

    _members_cache.set(key, fetched)
    return fetched


async def get_bot_profile() -> dict | None:
    async def load() -> dict | None:
        user = await _get("/users/@me")
        if not user:
            return None
        return {
            "username": user.get("username", ""),
            "avatar_url": avatar_url(str(user.get("id", "")), user.get("avatar")),
            "banner_url": (
                f"https://cdn.discordapp.com/banners/{user.get('id')}/{user.get('banner')}.png?size=512"
                if user.get("banner")
                else ""
            ),
            "verified": bool(user.get("verified", False)),
        }

    return await _bot_cache.fetch("bot", load)


async def get_bot_guild_ids() -> list[str]:
    """Every guild the bot is in.

    Cached and single-flighted: the affiliates allow-list, the user guild list
    and the status page all want this, and the paginated call is an easy way to
    get rate limited. A failed refresh keeps serving the previous list rather
    than reporting that the bot is in no guilds.
    """
    cached = _bot_guilds.get("all")
    if cached is not None:
        return cached

    async def load() -> list[str] | None:
        guilds: list[str] = []
        after = "0"
        while True:
            page = await _get("/users/@me/guilds", params={"limit": 200, "after": after})
            if page is None:
                return None
            if not page:
                break
            guilds.extend(str(entry["id"]) for entry in page)
            if len(page) < 200:
                break
            after = str(page[-1]["id"])
        return guilds

    fetched = await _bot_guilds.dedupe("all", load)
    if fetched is None:
        return _bot_guilds.stale("all") or []

    _bot_guilds.set("all", fetched)
    return fetched


# --- OAuth2 -----------------------------------------------------------------


def authorize_url(state: str) -> str:
    params = httpx.QueryParams(
        {
            "client_id": config.DISCORD_CLIENT_ID,
            "redirect_uri": config.DISCORD_REDIRECT_URI,
            "response_type": "code",
            "scope": "identify guilds",
            "state": state,
            "prompt": "none",
        }
    )
    return f"https://discord.com/oauth2/authorize?{params}"


async def exchange_code(code: str) -> dict | None:
    try:
        response = await _client().post(
            "/oauth2/token",
            data={
                "client_id": config.DISCORD_CLIENT_ID,
                "client_secret": config.DISCORD_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": config.DISCORD_REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    except httpx.HTTPError as exc:
        logger.warning("discord token exchange failed: %s", exc)
        return None

    if response.status_code >= 400:
        logger.warning("discord token exchange responded %s: %s", response.status_code, response.text[:300])
        return None
    return response.json()


async def refresh_token(token: str) -> dict | None:
    try:
        response = await _client().post(
            "/oauth2/token",
            data={
                "client_id": config.DISCORD_CLIENT_ID,
                "client_secret": config.DISCORD_CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": token,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    except httpx.HTTPError:
        return None
    return response.json() if response.status_code < 400 else None


async def _bearer_status(path: str, access_token: str) -> tuple[int, Any]:
    """A user token call with the status, 0 when Discord could not be reached."""
    try:
        response = await _client().get(path, headers={"Authorization": f"Bearer {access_token}"})
    except httpx.HTTPError as exc:
        logger.warning("discord bearer GET %s failed: %s", path, exc)
        return 0, None
    if response.status_code >= 400:
        logger.warning("discord bearer GET %s responded %s", path, response.status_code)
        return response.status_code, None
    return response.status_code, response.json()


async def _bearer(path: str, access_token: str) -> Any:
    return (await _bearer_status(path, access_token))[1]


async def current_user(access_token: str) -> dict | None:
    return await _bearer("/users/@me", access_token)


async def current_guilds(access_token: str) -> tuple[int, list[dict] | None]:
    status, result = await _bearer_status("/users/@me/guilds", access_token)
    return status, result if isinstance(result, list) else None
