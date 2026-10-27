"""Departments: LAPD, LASD, CHP and the like, each in its own Discord server.

A department belongs to a main server, the community it is part of, and is
created there by that server's management. It is then linked to the
department's own Discord server, which is where its members, ranks and roles
live.

Who may do what in a department comes from their roles in the department's
server. Access roles map a set of those roles to permissions. Two groups always
have every permission: management of the main server, who own the department,
and the department server's own owner and administrators, who run it.

Only permissions for features that exist are offered, so nobody is handed a
switch that does nothing. Each later feature adds its own.
"""

import logging
import re
from typing import Any

from app.core import db, permissions
from app.core.cache import TtlCache
from app.core.util import integer, new_id, now, text
from app.services import discord

logger = logging.getLogger(__name__)

PERMISSIONS: dict[str, str] = {
    "department.view": "Open the department dashboard",
    "settings.manage": "Change the department's ranks, access roles, details and shift settings",
    "shifts.use": "Go on duty",
    "shifts.manage": "Manage anybody's shifts and duty time",
    "callsigns.manage": "Assign callsigns and answer callsign requests",
    "promotions.manage": "Promote and demote members ranked below you",
    "infractions.manage": "Issue and revoke infractions on members ranked below you",
    "appeals.manage": "Decide infraction appeals",
    "deployments.host": "Host deployments",
    "deployments.manage": "End anybody's deployment, take deployments off quota and change attendance",
    "deployments.request": "Ask for a deployment",
    "live.view": "See the department's members in game and on the map",
    "loa.manage": "Accept, deny and end leaves of absence",
}

TEAMS = ("Police", "Sheriff", "Fire", "DOT", "Jail", "Civilian")

MAX_NAME = 80
MAX_SHORT = 12
MAX_RANKS = 50
MAX_ACCESS_ROLES = 25

_COLOUR = re.compile(r"^#[0-9a-fA-F]{6}$")

_servers: TtlCache[str] = TtlCache(ttl=30)


def _clean_colour(value: Any) -> str:
    colour = text(value).strip()
    return colour.lower() if _COLOUR.match(colour) else "#3b82f6"


def _ids(value: Any) -> list[str]:
    return [str(entry) for entry in value or [] if str(entry).isdigit()]


# A rank's own quotas: seconds on duty, deployments hosted and attended. None
# leaves the department's quota in place, 0 exempts the rank.
RANK_QUOTAS = {"quota": 7 * 24 * 3600, "host_quota": 50, "attend_quota": 50}


def _rank_quota(value: Any, limit: int) -> int | None:
    if value is None or value == "":
        return None
    return min(limit, max(0, integer(value)))


def _rank(rank: dict) -> dict:
    return {
        "id": text(rank.get("id")),
        "name": text(rank.get("name")),
        "role_id": text(rank.get("role_id")),
        **{key: _rank_quota(rank.get(key), limit) for key, limit in RANK_QUOTAS.items()},
    }


def serialise(document: dict) -> dict:
    return {
        "id": str(document.get("_id", "")),
        "main_guild_id": text(document.get("main_guild_id")),
        "guild_id": text(document.get("guild_id")),
        "name": text(document.get("name")),
        "short_name": text(document.get("short_name")),
        "colour": _clean_colour(document.get("colour")),
        "team": text(document.get("team")),
        "ranks": [_rank(rank) for rank in document.get("ranks") or [] if isinstance(rank, dict)],
        "access_roles": [
            {
                "id": text(entry.get("id")),
                "name": text(entry.get("name")),
                "role_ids": _ids(entry.get("role_ids")),
                "permissions": [key for key in entry.get("permissions") or [] if key in PERMISSIONS],
            }
            for entry in document.get("access_roles") or []
            if isinstance(entry, dict)
        ],
        "created_at": integer(document.get("created_at")),
    }


def details(fields: dict) -> dict:
    """Validated name, short name, colour and team, or raises ValueError."""
    name = text(fields.get("name")).strip()[:MAX_NAME]
    if len(name) < 2:
        raise ValueError("Give the department a name.")

    short_name = text(fields.get("short_name")).strip()[:MAX_SHORT]
    team = text(fields.get("team"))
    return {
        "name": name,
        "short_name": short_name or name[:MAX_SHORT],
        "colour": _clean_colour(fields.get("colour")),
        "team": team if team in TEAMS else "",
    }


async def for_server(main_guild_id: str) -> list[dict]:
    if not db.available():
        return []
    cursor = db.departments_col().find({"main_guild_id": str(main_guild_id)}).sort("created_at", 1)
    return await cursor.to_list(length=None)


async def find(department_id: str, main_guild_id: str = "") -> dict | None:
    if not db.available() or not department_id:
        return None
    query: dict = {"_id": str(department_id)}
    if main_guild_id:
        query["main_guild_id"] = str(main_guild_id)
    return await db.departments_col().find_one(query)


async def create(main_guild_id: str, fields: dict, by: str) -> dict:
    document = {
        "_id": new_id(),
        "main_guild_id": str(main_guild_id),
        "guild_id": "",
        **details(fields),
        "ranks": [],
        "access_roles": [],
        "created_at": now(),
        "created_by": str(by),
    }
    await db.departments_col().insert_one(document)
    return document


async def update_details(document: dict, fields: dict) -> dict:
    changes = details(fields)
    await db.departments_col().update_one({"_id": document["_id"]}, {"$set": {**changes, "updated_at": now()}})
    return {**document, **changes}


async def remove(document: dict) -> None:
    await db.departments_col().delete_one({"_id": document["_id"]})
    _servers.delete(text(document.get("guild_id")))


# --- linking -----------------------------------------------------------------


async def department_of_server(guild_id: str) -> str:
    """The department a Discord server is linked to, or "" for any other server."""
    guild_id = str(guild_id or "")
    if not guild_id or not db.available():
        return ""

    cached = _servers.get(guild_id)
    if cached is not None:
        return cached

    document = await db.departments_col().find_one({"guild_id": guild_id}, {"_id": 1})
    value = str(document["_id"]) if document else ""
    _servers.set(guild_id, value)
    return value



async def linkable_servers(main_guild_id: str, user_guilds: list[dict], discord_id: str) -> list[dict]:
    """Servers this person could link as a department server.

    The bot has to be in it, they have to be management there, and it cannot be
    the main server or a server another department already uses. Being
    management of the department's own server is what stops somebody linking a
    server they have nothing to do with.
    """
    bot_guilds = set(await discord.get_bot_guild_ids())
    taken = {
        text(entry.get("guild_id"))
        async for entry in db.departments_col().find({"guild_id": {"$ne": ""}}, {"guild_id": 1})
    }

    servers = []
    for entry in user_guilds:
        guild_id = str(entry.get("id"))
        if guild_id not in bot_guilds or guild_id == str(main_guild_id) or guild_id in taken:
            continue
        if await permissions.level_for(guild_id, discord_id) < permissions.MANAGEMENT:
            continue
        servers.append(
            {
                "id": guild_id,
                "name": text(entry.get("name")),
                "icon_url": (
                    f"https://cdn.discordapp.com/icons/{guild_id}/{entry['icon']}.png?size=64"
                    if entry.get("icon")
                    else ""
                ),
            }
        )
    return servers


async def link(document: dict, guild_id: str) -> None:
    await db.departments_col().update_one(
        {"_id": document["_id"]}, {"$set": {"guild_id": str(guild_id), "updated_at": now()}}
    )
    _servers.delete(str(guild_id))


async def unlink(document: dict) -> None:
    await db.departments_col().update_one(
        {"_id": document["_id"]}, {"$set": {"guild_id": "", "updated_at": now()}}
    )
    _servers.delete(text(document.get("guild_id")))


# --- access ------------------------------------------------------------------


async def is_owner(document: dict, discord_id: str) -> bool:
    """Management of the main server, or of the department's own server.

    They hold every permission and are not bound by rank.
    """
    if await permissions.level_for(text(document.get("main_guild_id")), discord_id) >= permissions.MANAGEMENT:
        return True
    guild_id = text(document.get("guild_id"))
    return bool(guild_id) and await permissions.level_for(guild_id, discord_id) >= permissions.MANAGEMENT


async def access(document: dict, discord_id: str) -> set[str]:
    """Every permission this person holds in the department."""
    if await is_owner(document, discord_id):
        return set(PERMISSIONS)

    guild_id = text(document.get("guild_id"))
    if not guild_id:
        return set()

    member = await discord.get_member(guild_id, discord_id)
    if not member:
        return set()

    return granted_by_roles(document, {str(role) for role in member.get("roles") or []})


def granted_by_roles(document: dict, held: set[str]) -> set[str]:
    """The permissions a set of roles gives through the access roles, owners aside."""
    granted: set[str] = set()
    for entry in document.get("access_roles") or []:
        if not isinstance(entry, dict):
            continue
        if held & set(_ids(entry.get("role_ids"))):
            granted |= {key for key in entry.get("permissions") or [] if key in PERMISSIONS}

    if granted:
        granted.add("department.view")
    return granted


async def mine(discord_id: str) -> list[tuple[dict, set[str]]]:
    """Departments this person can open, each with what they may do in it."""
    if not db.available():
        return []

    found = []
    async for document in db.departments_col().find({}).sort("created_at", 1):
        held = await access(document, discord_id)
        if "department.view" in held:
            found.append((document, held))
    return found


# --- settings ----------------------------------------------------------------


def clean_ranks(value: Any, role_ids: set[str]) -> list[dict]:
    """Ranks top to bottom, each tied to a role in the department server."""
    ranks = []
    seen: set[str] = set()
    for entry in value or []:
        if not isinstance(entry, dict):
            continue
        name = text(entry.get("name")).strip()[:MAX_NAME]
        role_id = str(entry.get("role_id") or "")
        if not name:
            raise ValueError("Every rank needs a name.")
        if role_id not in role_ids:
            raise ValueError(f"The role for {name} is not in the department server.")
        if role_id in seen:
            raise ValueError("Two ranks cannot share a role.")
        seen.add(role_id)
        ranks.append(_rank({**entry, "id": text(entry.get("id")) or new_id(), "name": name, "role_id": role_id}))
        if len(ranks) > MAX_RANKS:
            raise ValueError(f"A department can have up to {MAX_RANKS} ranks.")
    return ranks


def clean_access_roles(value: Any, role_ids: set[str]) -> list[dict]:
    entries = []
    for entry in value or []:
        if not isinstance(entry, dict):
            continue
        name = text(entry.get("name")).strip()[:MAX_NAME]
        if not name:
            raise ValueError("Every access role needs a name.")
        roles = [role for role in _ids(entry.get("role_ids")) if role in role_ids]
        if not roles:
            raise ValueError(f"Pick at least one role for {name}.")
        entries.append(
            {
                "id": text(entry.get("id")) or new_id(),
                "name": name,
                "role_ids": roles,
                "permissions": sorted({key for key in entry.get("permissions") or [] if key in PERMISSIONS}),
            }
        )
        if len(entries) > MAX_ACCESS_ROLES:
            raise ValueError(f"A department can have up to {MAX_ACCESS_ROLES} access roles.")
    return entries


async def save_settings(
    document: dict, ranks: list[dict], access_roles: list[dict], extra: dict | None = None
) -> None:
    """Saves ranks and access roles, plus any feature settings in `extra` (shifts, records, deployments, loas)."""
    changes: dict = {"ranks": ranks, "access_roles": access_roles, "updated_at": now(), **(extra or {})}
    await db.departments_col().update_one({"_id": document["_id"]}, {"$set": changes})
