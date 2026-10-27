import asyncio
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Path

from app import config
from app.core import db, permissions
from app.core.cache import TtlCache
from app.core.util import is_snowflake
from app.services import departments, discord

logger = logging.getLogger(__name__)

_sessions: TtlCache[dict] = TtlCache(ttl=300)


@dataclass
class SessionUser:
    token: str
    id: str
    discord_id: str
    username: str
    avatar: str

    @property
    def avatar_url(self) -> str:
        return discord.avatar_url(self.discord_id, self.avatar)


def session_cache() -> TtlCache[dict]:
    return _sessions


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def create_session(user: dict, oauth: dict | None = None) -> str:
    token = secrets.token_urlsafe(48)
    document = {
        "token": hash_token(token),
        "discord_id": str(user.get("id", "")),
        "username": user.get("global_name") or user.get("username") or "",
        "avatar": user.get("avatar") or "",
        "created_at": int(time.time()),
        "expires_at": time.time() + config.SESSION_TTL,
        "access_token": (oauth or {}).get("access_token", ""),
        "refresh_token": (oauth or {}).get("refresh_token", ""),
        "terminated": False,
    }
    await db.panel_sessions_col().insert_one(document)
    return token


_refreshing: dict[str, asyncio.Lock] = {}


async def session_guilds(token: str) -> list[dict]:
    """The servers the signed in member is in, read with their Discord token.

    Discord tokens expire after about a week, well before a session does, so an
    expired one is refreshed and saved. Anything that still fails raises rather
    than returning no servers, so a failure is never cached as an empty list.
    """
    hashed = hash_token(token)
    document = await db.panel_sessions_col().find_one({"token": hashed}) if db.available() else None
    access_token = (document or {}).get("access_token", "")
    if not access_token:
        raise HTTPException(status_code=401, detail="Sign in again to load your servers.")

    status, found = await discord.current_guilds(access_token)
    if status == 401:
        # Discord replaces the refresh token on every use, so two requests must
        # not both spend it. The second waits and reads what the first saved.
        async with _refreshing.setdefault(hashed, asyncio.Lock()):
            document = await db.panel_sessions_col().find_one({"token": hashed}) or {}
            if document.get("access_token") and document["access_token"] != access_token:
                access_token = document["access_token"]
            else:
                renewed = await discord.refresh_token(document.get("refresh_token") or "")
                if not renewed or not renewed.get("access_token"):
                    raise HTTPException(status_code=401, detail="Sign in again to load your servers.")
                access_token = renewed["access_token"]
                await db.panel_sessions_col().update_one(
                    {"token": hashed},
                    {
                        "$set": {
                            "access_token": access_token,
                            "refresh_token": renewed.get("refresh_token") or document.get("refresh_token", ""),
                        }
                    },
                )
        _refreshing.pop(hashed, None)
        status, found = await discord.current_guilds(access_token)

    if found is None:
        if status == 401:
            raise HTTPException(status_code=401, detail="Sign in again to load your servers.")
        raise HTTPException(status_code=502, detail="Discord did not return your servers, try again shortly.")
    return found


async def destroy_session(token: str) -> None:
    _sessions.delete(token)
    await db.panel_sessions_col().delete_one({"token": hash_token(token)})


async def lookup(token: str) -> dict | None:
    if not token or not db.available():
        return None

    cached = _sessions.get(token)
    if cached is not None:
        return cached

    async def load() -> dict | None:
        document = await db.panel_sessions_col().find_one({"token": hash_token(token)})
        if not document:
            return None
        if document.get("expires_at", 0) < time.time():
            await db.panel_sessions_col().delete_one({"_id": document["_id"]})
            return None
        return document

    document = await _sessions.dedupe(token, load)
    if document is not None:
        _sessions.set(token, document)
    return document


async def _session_from_header(authorization: str | None) -> SessionUser:
    token = (authorization or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    if not token:
        raise HTTPException(status_code=401, detail="Missing authorization.")

    document = await lookup(token)
    if not document:
        raise HTTPException(status_code=401, detail="Invalid or expired session.")

    if document.get("terminated"):
        raise HTTPException(status_code=403, detail={"Terminated": True})

    return SessionUser(
        token=token,
        id=str(document.get("_id", "")),
        discord_id=str(document.get("discord_id", "")),
        username=str(document.get("username", "")),
        avatar=str(document.get("avatar", "")),
    )


async def require_session(
    authorization: Annotated[str | None, Header()] = None,
) -> SessionUser:
    return await _session_from_header(authorization)


async def optional_session(
    authorization: Annotated[str | None, Header()] = None,
) -> SessionUser | None:
    if not authorization:
        return None
    try:
        return await _session_from_header(authorization)
    except HTTPException:
        return None


CurrentUser = Annotated[SessionUser, Depends(require_session)]
MaybeUser = Annotated[SessionUser | None, Depends(optional_session)]


@dataclass
class GuildContext:
    user: SessionUser
    guild_id: str
    level: int
    mode: str
    granted: dict[str, bool]

    @property
    def discord_id(self) -> str:
        return self.user.discord_id

    @property
    def username(self) -> str:
        return self.user.username

    @property
    def has_access(self) -> bool:
        """Whether this is somebody the staff gate would have let in."""
        return self.level > 0 or bool(self.granted)

    def at_least(self, level: int) -> bool:
        return self.level >= level

    def grants(self, key: str) -> bool:
        if self.level >= permissions.MANAGEMENT:
            return True
        return bool(self.granted.get(key))

    def require(self, level: int, key: str = "") -> None:
        if self.at_least(level):
            return
        if key and self.grants(key):
            return
        raise HTTPException(status_code=403, detail="You do not have permission to do that.")


async def _refuse_department(guild_id: str) -> None:
    if await departments.department_of_server(guild_id):
        raise HTTPException(
            status_code=404,
            detail="That server is a department server. Open it from the department dashboard.",
        )


async def guild_context(
    guild_id: Annotated[str, Path(alias="guild_id")],
    user: CurrentUser,
) -> GuildContext:
    if not is_snowflake(guild_id):
        raise HTTPException(status_code=404, detail="Unknown server.")
    await _refuse_department(guild_id)

    resolved = await permissions.resolve(guild_id, user.discord_id)
    if resolved["level"] <= 0 and not resolved["permissions"]:
        raise HTTPException(status_code=403, detail="You do not have access to that server.")

    return GuildContext(
        user=user,
        guild_id=guild_id,
        level=resolved["level"],
        mode=resolved["mode"],
        granted=resolved["permissions"],
    )


Guild = Annotated[GuildContext, Depends(guild_context)]


async def optional_guild_context(
    guild_id: Annotated[str, Path(alias="guild_id")],
    user: MaybeUser,
) -> GuildContext | None:
    """Guild access when a session is present, `None` when it is not.

    Used by routes the public server page reaches without a login; those check
    `None` and fall back to whatever the guild has chosen to make public.
    """
    if user is None or not is_snowflake(guild_id):
        return None
    if await departments.department_of_server(guild_id):
        return None

    resolved = await permissions.resolve(guild_id, user.discord_id)
    if resolved["level"] <= 0 and not resolved["permissions"]:
        return None

    return GuildContext(
        user=user,
        guild_id=guild_id,
        level=resolved["level"],
        mode=resolved["mode"],
        granted=resolved["permissions"],
    )


MaybeGuild = Annotated[GuildContext | None, Depends(optional_guild_context)]


async def member_context(
    guild_id: Annotated[str, Path(alias="guild_id")],
    user: CurrentUser,
) -> GuildContext:
    """A signed in user's standing in a guild, whether or not they are staff.

    For what a community member reaches with an account: an application, a
    ban appeal, their own record. Somebody who is not staff comes through at
    level 0 with nothing granted, so every route taking this has to decide
    for itself what they may see. They need not be in the Discord server at
    all, since a ban appeal can come from somebody banned from it.
    """
    if not is_snowflake(guild_id):
        raise HTTPException(status_code=404, detail="Unknown server.")
    await _refuse_department(guild_id)

    resolved = await permissions.resolve(guild_id, user.discord_id)
    return GuildContext(
        user=user,
        guild_id=guild_id,
        level=resolved["level"],
        mode=resolved["mode"],
        granted=resolved["permissions"],
    )


Member = Annotated[GuildContext, Depends(member_context)]


async def staff_context(context: Guild) -> GuildContext:
    context.require(permissions.MODERATOR)
    return context


StaffGuild = Annotated[GuildContext, Depends(staff_context)]


async def management_context(context: Guild) -> GuildContext:
    context.require(permissions.MANAGEMENT)
    return context


ManagementGuild = Annotated[GuildContext, Depends(management_context)]


def require_static_token(
    x_static_token: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """Guards the `/Internal/*` and `Sync*` routes the bot pushes to."""

    expected_static = config.PANEL_STATIC_AUTH
    expected_internal = config.INTERNAL_API_AUTH

    if expected_static and x_static_token == expected_static:
        return
    if expected_internal and authorization == expected_internal:
        return

    raise HTTPException(status_code=401, detail="Invalid authorization.")


InternalAuth = Depends(require_static_token)
