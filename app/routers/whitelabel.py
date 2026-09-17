import logging

from fastapi import APIRouter, Body, Path
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import CurrentUser, Guild
from app.core.util import integer, is_snowflake, new_id, now, text
from app.services import botipc, discord

logger = logging.getLogger(__name__)

router = APIRouter(tags=["whitelabel"])


def _spot(document: dict, guild_name: str = "") -> dict:
    return {
        "id": str(document.get("_id", "")),
        "expiry": integer(document.get("Expiry") or document.get("expiry")),
        "guild_id": str(document.get("GuildID") or ""),
        "guild_name": guild_name,
        "active": document.get("Status") in ("active", True),
    }


@router.get("/Users/Whitelabel")
async def user_whitelabel(user: CurrentUser) -> dict:
    """Subscription spots this user owns, with the guild each one is applied to."""
    if not db.available():
        return {"spots": [], "total": 0, "used": 0, "available": 0}

    cursor = db.whitelabel_col().find({"DiscordID": {"$in": [user.discord_id, int(user.discord_id)]}})
    documents = await cursor.to_list(length=None)

    spots = []
    for document in documents:
        guild_id = str(document.get("GuildID") or "")
        name = ""
        if is_snowflake(guild_id):
            guild = await discord.get_guild(guild_id)
            name = (guild or {}).get("name", "")
        spots.append(_spot(document, name))

    used = len([spot for spot in spots if spot["guild_id"]])
    return {"spots": spots, "total": len(spots), "used": used, "available": len(spots) - used}


@router.post("/Users/Whitelabel/Assign")
async def assign_spot(user: CurrentUser, body: dict = Body(default_factory=dict)):
    spot_id = text(body.get("spot_id"))
    guild_id = text(body.get("guild_id"))

    if not spot_id or not is_snowflake(guild_id):
        return JSONResponse({"message": "Pick a spot and a server."}, status_code=400)

    level = await permissions.level_for(guild_id, user.discord_id)
    if level < permissions.MANAGEMENT:
        return JSONResponse(
            {"message": "Only management of that server can apply a whitelabel spot."},
            status_code=403,
        )

    taken = await db.whitelabel_col().find_one({"GuildID": guild_id})
    if taken and str(taken.get("_id")) != spot_id:
        return JSONResponse({"message": "That server already has a whitelabel bot."}, status_code=409)

    result = await db.whitelabel_col().update_one(
        {"_id": spot_id, "DiscordID": {"$in": [user.discord_id, int(user.discord_id)]}},
        {"$set": {"GuildID": guild_id, "AssignedAt": now()}},
    )
    if not result.matched_count:
        return JSONResponse({"message": "That spot is not yours."}, status_code=404)

    return {"ok": True}


@router.post("/Users/Whitelabel/Unassign")
async def unassign_spot(user: CurrentUser, body: dict = Body(default_factory=dict)):
    spot_id = text(body.get("spot_id"))
    if not spot_id:
        return JSONResponse({"message": "Pick a spot first."}, status_code=400)

    document = await db.whitelabel_col().find_one(
        {"_id": spot_id, "DiscordID": {"$in": [user.discord_id, int(user.discord_id)]}}
    )
    if not document:
        return JSONResponse({"message": "That spot is not yours."}, status_code=404)

    guild_id = str(document.get("GuildID") or "")
    await db.whitelabel_col().update_one({"_id": spot_id}, {"$set": {"GuildID": ""}})

    if guild_id:
        # The bot resets the applied profile back to its defaults.
        await botipc.notify("/whitelabel_cancel", {"guild_id": int(guild_id), "notify": False})

    return {"ok": True}


@router.get("/{guild_id}/panel/whitelabel")
async def get_guild_whitelabel(context: Guild) -> dict:
    document = await db.whitelabel_col().find_one({"GuildID": context.guild_id})
    if not document:
        return {"active": False, "bot_name": "", "avatar_url": "", "banner_url": "", "bio": ""}

    profile = document.get("Profile") or {}
    return {
        "active": document.get("Status") in ("active", True),
        "bot_name": text(profile.get("bot_name")),
        "avatar_url": text(profile.get("avatar_url")),
        "banner_url": text(profile.get("banner_url")),
        "bio": text(profile.get("bio")),
    }


@router.put("/{guild_id}/panel/whitelabel")
async def save_guild_whitelabel(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.whitelabel.manage")

    document = await db.whitelabel_col().find_one({"GuildID": context.guild_id})
    if not document:
        return JSONResponse(
            {"message": "This server does not have a whitelabel subscription."}, status_code=404
        )

    profile = {
        "bot_name": text(body.get("bot_name"))[:32],
        "avatar_url": text(body.get("avatar_url"))[:500],
        "banner_url": text(body.get("banner_url"))[:500],
        "bio": text(body.get("bio"))[:400],
    }

    await db.whitelabel_col().update_one(
        {"_id": document["_id"]}, {"$set": {"Profile": profile, "UpdatedAt": now()}}
    )

    status, reply = await botipc.post(
        "/whitelabel_update", {"guild_id": int(context.guild_id), **profile}
    )
    if status >= 400:
        return JSONResponse(
            {"message": text(reply.get("detail")) or "Could not apply those whitelabel settings."},
            status_code=502,
        )

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Updated whitelabel settings", "/dashboard/whitelabel", profile,
    )
    return {"ok": True}
