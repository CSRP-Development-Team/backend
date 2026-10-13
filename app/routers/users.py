import datetime
import logging
from collections import defaultdict

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel

from app.core import db, permissions
from app.core.auth import CurrentUser, hash_token, session_cache
from app.core.cache import TtlCache
from app.core.util import integer, is_snowflake, now, text
from app.services import departments, discord, roblox, settings as settings_service
from app.services.shifts import elapsed

logger = logging.getLogger(__name__)

router = APIRouter(tags=["users"])

_guilds: TtlCache[list[dict]] = TtlCache(ttl=300)
_affiliates: TtlCache[list[dict]] = TtlCache(ttl=300)

PREFERENCE_KEYS = [
    "ModView",
    "ShiftView",
    "StaffView",
    "ERLCView",
    "LogView",
    "TodoView",
    "MapView",
    "AutomaticShifts",
    "ShiftReports",
    "Punishments",
    "AIPredictions",
    "CompactMode",
]

PREFERENCE_DEFAULTS = {
    "ModView": True,
    "ShiftView": True,
    "StaffView": True,
    "ERLCView": True,
    "LogView": True,
    "TodoView": True,
    "MapView": True,
    "AutomaticShifts": False,
    "ShiftReports": False,
    "Punishments": False,
    "AIPredictions": False,
    "CompactMode": False,
}


@router.get("/Users/Session")
async def session(user: CurrentUser) -> dict:
    return {
        "User": {
            "ID": user.id,
            "DiscordID": user.discord_id,
            "Username": user.username,
            "Avatar": user.avatar,
        }
    }


# --- guild list -------------------------------------------------------------


async def _application_access(guild_id: str, user_id: str) -> bool:
    """True when the member can review applications without being management."""
    if not db.available():
        return False

    member = await discord.get_member(guild_id, user_id)
    if not member:
        return False

    member_roles = {str(entry) for entry in member.get("roles", [])}
    cursor = db.applications_col().find({"guildID": str(guild_id)}, {"editorRoles": 1})
    async for document in cursor:
        editors = {str(entry) for entry in document.get("editorRoles") or []}
        if editors & member_roles:
            return True
    return False


async def _build_guilds(user: CurrentUser) -> list[dict]:
    document = (
        await db.panel_sessions_col().find_one({"token": hash_token(user.token)})
        if db.available()
        else None
    )
    access_token = (document or {}).get("access_token", "")

    mutual: list[dict] = []
    bot_guilds = set(await discord.get_bot_guild_ids())

    user_guilds = await discord.current_guilds(access_token) if access_token else []
    candidates = [entry for entry in user_guilds if str(entry.get("id")) in bot_guilds]

    pinned_ids: set[str] = set()
    if db.available():
        pinned = await db.pinned_col().find_one({"_id": user.discord_id})
        pinned_ids = {str(entry) for entry in (pinned or {}).get("guilds", [])}

    for entry in candidates:
        guild_id = str(entry.get("id"))
        level = await permissions.level_for(guild_id, user.discord_id)
        reviewer = await _application_access(guild_id, user.discord_id)
        resolved = await permissions.resolve(guild_id, user.discord_id)

        department_id = await departments.department_of_server(guild_id)
        if department_id:
            document = await departments.find(department_id)
            if not document or "department.view" not in await departments.access(document, user.discord_id):
                continue
        elif level <= 0 and not reviewer and not resolved["permissions"]:
            continue

        stored = await settings_service.load(guild_id)
        overview = stored.get("server_overview") or {}

        mutual.append(
            {
                "ID": guild_id,
                "Name": entry.get("name") or "Unknown Server",
                "Icon": entry.get("icon") or "",
                "Banner": entry.get("banner") or "",
                "PermissionLevel": level,
                "ApplicationAccess": reviewer,
                "OverviewEnabled": (overview or {}).get("enabled", True) is not False,
                "Pinned": guild_id in pinned_ids,
                "Department": department_id,
            }
        )

    return mutual


@router.get("/Users/Guilds")
async def guilds(user: CurrentUser) -> dict:
    cached = _guilds.get(user.discord_id)
    if cached is not None:
        return {"Guilds": cached}

    value = await _guilds.dedupe(user.discord_id, lambda: _build_guilds(user))
    _guilds.set(user.discord_id, value)
    return {"Guilds": value}


@router.get("/Users/ForceGuilds")
async def force_guilds(user: CurrentUser) -> dict:
    _guilds.delete(user.discord_id)
    value = await _build_guilds(user)
    _guilds.set(user.discord_id, value)
    return {"Guilds": value}


@router.post("/Users/PinGuild/{guild_id}")
async def pin_guild(user: CurrentUser, guild_id: str = Path()) -> dict:
    if not is_snowflake(guild_id):
        raise HTTPException(status_code=404, detail="Unknown server.")

    document = await db.pinned_col().find_one({"_id": user.discord_id}) or {}
    current = {str(entry) for entry in document.get("guilds", [])}

    pinned = guild_id not in current
    if pinned:
        current.add(guild_id)
    else:
        current.discard(guild_id)

    await db.pinned_col().update_one(
        {"_id": user.discord_id}, {"$set": {"guilds": sorted(current)}}, upsert=True
    )
    _guilds.delete(user.discord_id)

    return {"pinned": pinned}


@router.get("/Users/GetUserInfo/{discord_id}")
async def user_info(discord_id: str = Path()) -> dict:
    profile = await discord.get_user(discord_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Unknown user.")

    return {"Username": profile.get("username", ""), "Avatar": profile.get("avatar") or ""}


# --- preferences ------------------------------------------------------------


class Preferences(BaseModel):
    ModView: bool = True
    ShiftView: bool = True
    StaffView: bool = True
    ERLCView: bool = True
    LogView: bool = True
    TodoView: bool = True
    MapView: bool = True
    AutomaticShifts: bool = False
    ShiftReports: bool = False
    Punishments: bool = False
    AIPredictions: bool = False
    CompactMode: bool = False


@router.get("/Users/Preferences")
async def get_preferences(user: CurrentUser) -> dict:
    document = await db.preferences_col().find_one({"_id": user.discord_id}) or {}
    return {key: bool(document.get(key, PREFERENCE_DEFAULTS[key])) for key in PREFERENCE_KEYS}


@router.post("/Users/Preferences")
async def save_preferences(user: CurrentUser, body: Preferences) -> dict:
    values = {key: bool(getattr(body, key)) for key in PREFERENCE_KEYS}
    await db.preferences_col().update_one({"_id": user.discord_id}, {"$set": values}, upsert=True)
    return {"ok": True, **values}


# --- stats ------------------------------------------------------------------


@router.get("/Users/Stats")
async def stats(
    user: CurrentUser,
    days: int = Query(default=30),
    year: int | None = Query(default=None),
) -> dict:
    if not db.available():
        raise HTTPException(status_code=503, detail="Statistics are unavailable right now.")

    if year:
        start = int(datetime.datetime(year, 1, 1, tzinfo=datetime.timezone.utc).timestamp())
        end = int(datetime.datetime(year + 1, 1, 1, tzinfo=datetime.timezone.utc).timestamp())
        window = 366
    else:
        window = max(1, min(365, days))
        end = now()
        start = end - window * 86_400

    user_id = int(user.discord_id)

    shifts = await db.shifts_col().find(
        {"UserID": user_id, "StartEpoch": {"$gte": start, "$lt": end}}
    ).to_list(length=None)

    punishments = await db.punishments_col().find(
        {"ModeratorID": user_id, "Epoch": {"$gte": start, "$lt": end}}
    ).to_list(length=None)

    earliest_shift = await db.shifts_col().find_one({"UserID": user_id}, sort=[("StartEpoch", 1)])

    durations = [elapsed(entry) for entry in shifts if entry.get("EndEpoch")]
    total_seconds = sum(durations)

    by_type: dict[str, int] = defaultdict(int)
    for entry in punishments:
        by_type[text(entry.get("Type"), "Unknown")] += 1

    daily: dict[str, dict[str, int]] = defaultdict(lambda: {"moderations": 0, "shifts": 0, "seconds": 0})

    def day_key(epoch: int) -> str:
        return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%d")

    for entry in shifts:
        key = day_key(integer(entry.get("StartEpoch")))
        daily[key]["shifts"] += 1
        daily[key]["seconds"] += elapsed(entry)

    for entry in punishments:
        daily[day_key(integer(entry.get("Epoch")))]["moderations"] += 1

    guild_ids = {str(entry.get("Guild")) for entry in shifts if entry.get("Guild")}

    return {
        "days": window,
        "earliest": integer((earliest_shift or {}).get("StartEpoch")),
        "shifts": len(shifts),
        "on_duty_seconds": total_seconds,
        "longest_shift": max(durations, default=0),
        "average_shift": int(total_seconds / len(durations)) if durations else 0,
        "moderations": len(punishments),
        "moderations_by_type": dict(by_type),
        "guilds": len(guild_ids),
        "daily": dict(daily),
    }


# --- linked Roblox account --------------------------------------------------


async def roblox_link(discord_id: str) -> dict | None:
    if not db.available():
        return None
    return await db.oauth2_col().find_one({"discord_id": int(discord_id)})


async def roblox_payload(discord_id: str) -> dict:
    link = await roblox_link(discord_id)
    if not link:
        return {}

    roblox_id = link.get("roblox_id")
    profile = await roblox.get_user(roblox_id) if roblox_id else None
    if not profile:
        return {}

    thumbnails = await roblox.thumbnails([int(roblox_id)])

    return {
        "RobloxID": int(roblox_id),
        "Username": profile.get("name", ""),
        "DisplayName": profile.get("displayName", ""),
        "JoinDate": profile.get("created", ""),
        "ThumbnailURL": thumbnails.get(str(roblox_id), ""),
    }


@router.get("/Users/Roblox")
async def get_roblox(user: CurrentUser) -> dict:
    return await roblox_payload(user.discord_id)


@router.delete("/Users/Roblox")
async def unlink_roblox(user: CurrentUser) -> dict:
    await db.oauth2_col().delete_many({"discord_id": int(user.discord_id)})
    return {"ok": True}


@router.post("/Users/RefreshProfile")
async def refresh_profile(user: CurrentUser) -> dict:
    profile = await discord.get_user(user.discord_id)
    if not profile:
        raise HTTPException(status_code=502, detail="Discord did not answer, try again shortly.")

    username = profile.get("global_name") or profile.get("username") or ""
    avatar = profile.get("avatar") or ""

    await db.panel_sessions_col().update_many(
        {"discord_id": user.discord_id}, {"$set": {"username": username, "avatar": avatar}}
    )
    _guilds.delete(user.discord_id)
    session_cache().delete(user.token)

    return {"Username": username, "Avatar": avatar}


# --- affiliates -------------------------------------------------------------


async def _build_affiliates() -> list[dict]:
    """Every guild the bot serves, enriched with affiliate branding when set.

    The frontend intersects the user's guild list with these IDs, so entries
    without a `Name` act purely as an allow-list and never render in the
    affiliates UI.
    """
    stored: dict[str, dict] = {}
    if db.available():
        async for document in db.affiliates_col().find({}):
            stored[str(document.get("_id"))] = document

    entries: list[dict] = []
    for guild_id in await discord.get_bot_guild_ids():
        document = stored.get(guild_id)
        if document:
            entries.append(
                {
                    "ID": guild_id,
                    "Name": text(document.get("name")),
                    "Slogan": text(document.get("slogan")),
                    "Testimony": text(document.get("testimony")),
                    "Invite": text(document.get("invite")),
                    "Logo": text(document.get("logo")),
                    "Color": text(document.get("color")),
                    "Images": [str(entry) for entry in document.get("images") or []],
                }
            )
        else:
            entries.append({"ID": guild_id})

    return entries


@router.get("/Users/Affiliates")
async def affiliates() -> dict:
    cached = _affiliates.get("affiliates")
    if cached is not None:
        return {"Affiliates": cached}

    value = await _affiliates.dedupe("affiliates", _build_affiliates)
    _affiliates.set("affiliates", value)
    return {"Affiliates": value}


def forget_guilds(discord_id: str) -> None:
    _guilds.delete(discord_id)
