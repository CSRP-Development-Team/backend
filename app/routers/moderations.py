import logging

from fastapi import APIRouter, Body, Query
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import Guild, Member, StaffGuild
from app.core.events import broker
from app.core.util import integer, text
from app.services import botipc, moderations

logger = logging.getLogger(__name__)

router = APIRouter(tags=["moderations"])


@router.get("/{guild_id}/GetModerations")
async def get_moderations(
    context: Guild,
    Limit: int = Query(default=60),
    Skip: int = Query(default=0),
    WithTotal: str = Query(default=""),
    TypeFilter: str = Query(default=""),
    Username: str = Query(default=""),
    UserID: str = Query(default=""),
    ReasonContains: str = Query(default=""),
    BeforeSnowflake: str = Query(default=""),
) -> dict:
    if not db.available():
        return {"Moderations": [], "Total": 0}

    query = moderations.build_query(
        context.guild_id,
        {
            "TypeFilter": TypeFilter,
            "Username": Username,
            "UserID": UserID,
            "ReasonContains": ReasonContains,
            "BeforeSnowflake": BeforeSnowflake,
        },
    )

    limit = max(1, min(500, Limit))
    cursor = db.punishments_col().find(query).sort("Epoch", -1).skip(max(0, Skip)).limit(limit)
    documents = await cursor.to_list(length=limit)

    payload = {"Moderations": await moderations.decorate(documents)}
    if WithTotal:
        payload["Total"] = await db.punishments_col().count_documents(query)

    return payload


@router.get("/{guild_id}/GetMyModerations")
async def my_moderations(context: Member) -> dict:
    """The public server page shows a player their own record once linked."""
    link = await db.oauth2_col().find_one({"discord_id": int(context.discord_id)})
    if not link or not link.get("roblox_id"):
        return {"Linked": False, "Moderations": []}

    roblox_id = int(link["roblox_id"])
    cursor = (
        db.punishments_col()
        .find({"Guild": int(context.guild_id), "UserID": roblox_id})
        .sort("Epoch", -1)
        .limit(100)
    )
    documents = await cursor.to_list(length=100)

    return {"Linked": True, "Moderations": await moderations.decorate(documents)}


@router.get("/{guild_id}/GetModeratorActivityInfo/{user_id}")
async def moderator_activity(context: Guild, user_id: str) -> dict:
    cursor = (
        db.punishments_col()
        .find({"Guild": int(context.guild_id), "ModeratorID": int(user_id)})
        .sort("Epoch", -1)
        .limit(200)
    )
    documents = await cursor.to_list(length=200)
    return {"Moderations": await moderations.decorate(documents)}


@router.post("/{guild_id}/CreateModeration")
async def create_moderation(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MODERATOR, "panel.moderation.create")

    username = text(body.get("Username")).strip()
    user_id = str(body.get("UserID") or "").strip()
    punishment_type = text(body.get("Type")).strip()
    reason = text(body.get("Reason")).strip()

    if not username or not user_id:
        return JSONResponse({"message": "Pick a player first."}, status_code=400)
    if not punishment_type:
        return JSONResponse({"message": "Pick a punishment type."}, status_code=400)
    if not reason:
        return JSONResponse({"message": "A reason is required."}, status_code=400)

    document = await moderations.create(
        context.guild_id,
        user_id=user_id,
        username=username,
        punishment_type=punishment_type,
        reason=reason,
        moderator_id=context.discord_id,
        moderator=context.username,
        until_epoch=integer(body.get("untilEpoch")),
    )

    # The bot owns the log embeds and any in-game effect of the punishment.
    await botipc.notify(
        "/punishment_logged",
        {
            "guild_id": int(context.guild_id),
            "punishment_id": str(document["_id"]),
            "type": punishment_type,
            "username": username,
            "user_id": user_id,
            "reason": reason,
            "moderator_id": int(context.discord_id),
        },
    )

    broker.publish(context.guild_id, "createModeration", {"id": str(document["_id"])})
    await record(
        context.guild_id,
        context.discord_id,
        context.username,
        context.level,
        f"Logged a {punishment_type}",
        "/panel",
        {"username": username, "reason": reason},
    )

    return {"ok": True, "ID": str(document["_id"])}


@router.patch("/{guild_id}/UpdatePunishment")
async def update_punishment(context: Guild, ID: str = Query(default=""), body: dict = Body(default_factory=dict)):
    context.require(permissions.ADMINISTRATOR, "panel.moderation.update")

    document = await moderations.find_one(context.guild_id, ID)
    if not document:
        return JSONResponse({"message": "That moderation no longer exists."}, status_code=404)

    patch = {"Reason": text(body.get("Reason"), text(document.get("Reason")))}
    if text(body.get("Type")):
        patch["Type"] = text(body.get("Type"))

    await db.punishments_col().update_one({"_id": document["_id"]}, {"$set": patch})

    broker.publish(context.guild_id, "updateModeration", {"id": str(document["_id"])})
    await record(
        context.guild_id,
        context.discord_id,
        context.username,
        context.level,
        "Edited a moderation",
        "/panel",
        {"id": str(document["_id"]), **patch},
    )

    return {"ok": True}


@router.delete("/{guild_id}/DeletePunishment")
async def delete_punishment(context: Guild, ID: str = Query(default="")):
    context.require(permissions.ADMINISTRATOR, "panel.moderation.delete")

    document = await moderations.find_one(context.guild_id, ID)
    if not document:
        return JSONResponse({"message": "That moderation no longer exists."}, status_code=404)

    # Keep a copy the way the bot's bulk deletion does, so nothing is lost.
    await db.recovery_col().insert_one({**document, "_id": f"recovery-{document['_id']}"})
    await db.punishments_col().delete_one({"_id": document["_id"]})

    broker.publish(context.guild_id, "deleteModeration", {"id": str(document["_id"])})
    await record(
        context.guild_id,
        context.discord_id,
        context.username,
        context.level,
        "Deleted a moderation",
        "/panel",
        {"id": str(document["_id"]), "username": text(document.get("Username"))},
    )

    return {"ok": True}
