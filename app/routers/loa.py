import logging

from fastapi import APIRouter, Body, Path
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import Guild
from app.core.util import integer, now, text
from app.services import botipc

logger = logging.getLogger(__name__)

router = APIRouter(tags=["loa"])

SECTION = "loa"


def _identifier(guild_id: str, user_id: str, started_at: int) -> str:
    """The frontend derives the start time from the third segment of the ID."""
    return f"{guild_id}_{user_id}_{started_at}"


def _loa(document: dict) -> dict:
    return {
        "ID": text(document.get("_id")),
        "UserID": str(document.get("UserID", "")),
        "Guild": str(document.get("Guild", "")),
        "Type": text(document.get("Type"), "LOA"),
        "Reason": text(document.get("Reason"), "No reason given"),
        "StartEpoch": integer(document.get("StartEpoch")),
        "Expiry": integer(document.get("EndEpoch") or document.get("Expiry")),
        "Expired": integer(document.get("EndEpoch") or document.get("Expiry")) < now(),
        "Accepted": document.get("Status") == "accepted" or document.get("Accepted") is True,
        "Denied": document.get("Status") == "denied" or document.get("Denied") is True,
    }


async def _find(guild_id: str, loa_id: str) -> dict | None:
    return await db.loas_col().find_one({"_id": loa_id, "Guild": int(guild_id)})


@router.get("/{guild_id}/GetServerLOAs")
async def server_loas(context: Guild) -> dict:
    context.require(permissions.ADMINISTRATOR, permissions.view_key(SECTION))

    cursor = db.loas_col().find({"Guild": int(context.guild_id)}).sort("StartEpoch", -1).limit(500)
    documents = await cursor.to_list(length=500)
    return {"LOAs": [_loa(entry) for entry in documents]}


@router.get("/{guild_id}/GetUserLOAs")
async def user_loas(context: Guild) -> dict:
    cursor = db.loas_col().find(
        {"Guild": int(context.guild_id), "UserID": int(context.discord_id)}
    ).sort("StartEpoch", -1)
    documents = await cursor.to_list(length=None)
    return {"LOAs": [_loa(entry) for entry in documents]}


@router.post("/{guild_id}/StartUserLOA")
async def start_user_loa(context: Guild, body: dict = Body(default_factory=dict)):
    started = now()
    expiry = integer(body.get("expiry"))
    if expiry <= started:
        return JSONResponse({"message": "Pick an end date in the future."}, status_code=400)

    document = {
        "_id": _identifier(context.guild_id, context.discord_id, started),
        "UserID": int(context.discord_id),
        "Guild": int(context.guild_id),
        "Type": text(body.get("type"), "LOA"),
        "StartEpoch": started,
        "EndEpoch": expiry,
        "Expiry": expiry,
        "Reason": text(body.get("reason"), "No reason given")[:1000],
        "Status": "pending",
    }
    await db.loas_col().insert_one(document)

    # The bot posts the approve/deny menu in the staff channel.
    await botipc.notify(
        "/send_loa",
        {
            "guild_id": int(context.guild_id),
            "loa_id": document["_id"],
            "user_id": int(context.discord_id),
            "type": document["Type"],
            "reason": document["Reason"],
            "expiry": expiry,
        },
    )

    return {"ok": True, "ID": document["_id"]}


@router.post("/{guild_id}/{user_id}/ForceStartLOA")
async def force_start_loa(context: Guild, user_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    started = now()
    expiry = integer(body.get("expiry"))
    if expiry <= started:
        return JSONResponse({"message": "Pick an end date in the future."}, status_code=400)

    document = {
        "_id": _identifier(context.guild_id, user_id, started),
        "UserID": int(user_id),
        "Guild": int(context.guild_id),
        "Type": text(body.get("type"), "LOA"),
        "StartEpoch": started,
        "EndEpoch": expiry,
        "Expiry": expiry,
        "Reason": text(body.get("reason"), "No reason given")[:1000],
        "Status": "accepted",
        "ReviewedBy": int(context.discord_id),
    }
    await db.loas_col().insert_one(document)

    await botipc.notify(
        "/accept_loa",
        {"guild_id": int(context.guild_id), "loa_id": document["_id"], "reviewer_id": int(context.discord_id)},
    )
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Started a leave of absence for a member", f"/dashboard/{SECTION}", {"user_id": user_id},
    )

    return {"ok": True, "ID": document["_id"]}


@router.post("/{guild_id}/{loa_id}/AcceptLOA")
async def accept_loa(context: Guild, loa_id: str = Path()):
    context.require(permissions.ADMINISTRATOR, permissions.manage_key(SECTION))

    result = await db.loas_col().update_one(
        {"_id": loa_id, "Guild": int(context.guild_id)},
        {"$set": {"Status": "accepted", "Accepted": True, "ReviewedBy": int(context.discord_id)}},
    )
    if not result.matched_count:
        return JSONResponse({"message": "That request no longer exists."}, status_code=404)

    await botipc.notify(
        "/accept_loa",
        {"guild_id": int(context.guild_id), "loa_id": loa_id, "reviewer_id": int(context.discord_id)},
    )
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Accepted a leave request", f"/dashboard/{SECTION}", {"id": loa_id},
    )
    return {"ok": True}


@router.post("/{guild_id}/{loa_id}/DenyLOA")
async def deny_loa(context: Guild, loa_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.ADMINISTRATOR, permissions.manage_key(SECTION))

    result = await db.loas_col().update_one(
        {"_id": loa_id, "Guild": int(context.guild_id)},
        {
            "$set": {
                "Status": "denied",
                "Denied": True,
                "ReviewedBy": int(context.discord_id),
                "DenialReason": text(body.get("reason"))[:1000],
            }
        },
    )
    if not result.matched_count:
        return JSONResponse({"message": "That request no longer exists."}, status_code=404)

    await botipc.notify(
        "/deny_loa",
        {
            "guild_id": int(context.guild_id),
            "loa_id": loa_id,
            "reviewer_id": int(context.discord_id),
            "reason": text(body.get("reason")),
        },
    )
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Denied a leave request", f"/dashboard/{SECTION}", {"id": loa_id},
    )
    return {"ok": True}


@router.patch("/{guild_id}/{loa_id}/ForceEndLOA")
async def force_end_loa(context: Guild, loa_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    result = await db.loas_col().update_one(
        {"_id": loa_id, "Guild": int(context.guild_id)},
        {"$set": {"EndEpoch": now(), "Expiry": now(), "Expired": True}},
    )
    if not result.matched_count:
        return JSONResponse({"message": "That leave no longer exists."}, status_code=404)
    return {"ok": True}


@router.patch("/{guild_id}/{loa_id}/EndUserLOA")
async def end_user_loa(context: Guild, loa_id: str = Path()):
    document = await _find(context.guild_id, loa_id)
    if not document:
        return JSONResponse({"message": "That leave no longer exists."}, status_code=404)
    if str(document.get("UserID")) != context.discord_id:
        context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    await db.loas_col().update_one(
        {"_id": loa_id}, {"$set": {"EndEpoch": now(), "Expiry": now(), "Expired": True}}
    )
    return {"ok": True}


@router.post("/{guild_id}/EndMyLOA/{loa_id}")
async def end_my_loa(context: Guild, loa_id: str = Path()):
    document = await _find(context.guild_id, loa_id)
    if not document:
        return JSONResponse({"message": "That leave no longer exists."}, status_code=404)
    if str(document.get("UserID")) != context.discord_id:
        return JSONResponse({"message": "That leave is not yours."}, status_code=403)

    await db.loas_col().update_one(
        {"_id": loa_id}, {"$set": {"EndEpoch": now(), "Expiry": now(), "Expired": True}}
    )
    return {"ok": True}


@router.delete("/{guild_id}/{loa_id}/DeleteUserLOA")
async def delete_loa(context: Guild, loa_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    await db.loas_col().delete_one({"_id": loa_id, "Guild": int(context.guild_id)})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Deleted a leave record", f"/dashboard/{SECTION}", {"id": loa_id},
    )
    return {"ok": True}
