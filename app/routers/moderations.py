import logging

from fastapi import APIRouter, Body, Query
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import Guild, Member, StaffGuild
from app.core.events import broker
from app.core.util import integer, text
from app.services import botipc, discord, moderations, prc, roblox, settings as settings_service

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


SERVER_NOT_RUNNING = "The In-Game Server Isn't Running"


def _server_not_running(status: int, body: dict) -> bool:
    """Whether ER:LC refused because the private server is empty or off.

    3002 is ER:LC's code for exactly that. A 422 without a code is read the
    same way, as the rest of the backend already does.
    """
    code = integer((body or {}).get("code"))
    return code == 3002 or (status == 422 and not code)


async def may_complete_bolos(context) -> bool:
    """Whether this person may complete BOLOs, which bans the player in game.

    Admins and management always may. So may anybody holding a role picked
    under the punishment settings, which is how in-game admins get it without
    being given admin over the whole bot, and anybody a permission role grants
    it to.
    """
    if context.at_least(permissions.ADMINISTRATOR):
        return True
    if context.grants("panel.moderation.complete") or context.grants("panel.moderation.update"):
        return True

    stored = await settings_service.load(context.guild_id)
    allowed = {
        str(role) for role in (stored.get("punishments") or {}).get("bolo_complete_roles") or []
    }
    if not allowed:
        return False

    member = await discord.get_member(context.guild_id, context.discord_id)
    held = {str(role) for role in (member or {}).get("roles") or []}
    return bool(allowed & held)


async def _bolo_roblox_id(document: dict) -> str:
    """The ROBLOX id a BOLO is against, looking the username up if it has none.

    Ids are stored as numbers, which `text` treats as missing, so they are
    read with `str` instead. Reading them through `text` made every BOLO look
    like it had no account.
    """
    stored = document.get("UserID")
    if stored is not None and str(stored).isdigit():
        return str(stored)

    username = text(document.get("Username"))
    if not username:
        return ""

    found = await roblox.get_user_by_username(username)
    found_id = (found or {}).get("id")
    return str(found_id) if found_id is not None and str(found_id).isdigit() else ""


@router.get("/{guild_id}/CanCompleteBolos")
async def can_complete_bolos(context: Guild) -> dict:
    return {"allowed": await may_complete_bolos(context)}


@router.post("/{guild_id}/CompleteBolo")
async def complete_bolo(context: Guild, ID: str = Query(default="")):
    """Ban a BOLO's player in game, and only then mark the BOLO complete.

    The player comes from the BOLO itself, never from the caller, so this
    cannot be used to ban anybody a BOLO was not raised against. Who may use
    it is decided by `may_complete_bolos`.
    """
    if not await may_complete_bolos(context):
        return JSONResponse(
            {"message": "You are not allowed to complete BOLOs."}, status_code=403
        )

    document = await moderations.find_one(context.guild_id, ID)
    if not document or text(document.get("Type")).lower() != "bolo":
        return JSONResponse(
            {"message": "That BOLO no longer exists, or is already complete."}, status_code=404
        )

    roblox_id = await _bolo_roblox_id(document)
    if not roblox_id:
        return JSONResponse(
            {"message": "The ROBLOX account on this BOLO could not be found."}, status_code=400
        )

    status, body = await prc.run_command(context.guild_id, f":ban {roblox_id}")
    if status != 200:
        if _server_not_running(status, body):
            return JSONResponse({"message": SERVER_NOT_RUNNING, "offline": True}, status_code=409)
        message = text((body or {}).get("message")) or "The ban could not be run in game."
        return JSONResponse({"message": message}, status_code=429 if status == 429 else 400)

    note = (
        f"BOLO marked as complete by {context.username}. Original BOLO Reason was "
        f"{text(document.get('Reason'))} made by {text(document.get('Moderator'))}."
    )
    await db.punishments_col().update_one(
        {"_id": document["_id"]}, {"$set": {"Type": "Ban", "Reason": note}}
    )

    broker.publish(context.guild_id, "updateModeration", {"id": str(document["_id"])})
    await record(
        context.guild_id,
        context.discord_id,
        context.username,
        context.level,
        "Completed a BOLO",
        "/panel",
        {"username": text(document.get("Username")), "roblox_id": roblox_id},
    )

    return {"ok": True}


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
