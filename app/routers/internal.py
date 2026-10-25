"""Endpoints the bot pushes to.

The bot fires these whenever something changes on its side so the panel's live
feed reacts without polling. They authenticate with the shared static token,
never a user session.
"""

import logging

from fastapi import APIRouter, Body, Depends, Path, Query
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.auth import require_static_token
from app.core.events import broker
from app.core.util import integer, new_id, now, text
from app.services import discord, erlc, todo
from app.services.erlc import ErlcUnavailable

logger = logging.getLogger(__name__)

router = APIRouter(tags=["internal"], dependencies=[Depends(require_static_token)])


@router.post("/{guild_id}/SyncStartShift")
async def sync_start_shift(guild_id: str = Path(), ID: str = Query(default="")):
    broker.publish(guild_id, "startShift", {"id": ID})
    return {"ok": True}


@router.post("/{guild_id}/SyncEndShift")
async def sync_end_shift(guild_id: str = Path(), ID: str = Query(default="")):
    broker.publish(guild_id, "endShift", {"id": ID})
    return {"ok": True}


@router.get("/{guild_id}/SyncCreatePunishment")
@router.post("/{guild_id}/SyncCreatePunishment")
async def sync_create_punishment(guild_id: str = Path(), ID: str = Query(default="")):
    broker.publish(guild_id, "createModeration", {"id": ID})
    return {"ok": True}


@router.get("/{guild_id}/SyncDeletePunishment")
@router.post("/{guild_id}/SyncDeletePunishment")
async def sync_delete_punishment(guild_id: str = Path(), ID: str = Query(default="")):
    broker.publish(guild_id, "deleteModeration", {"id": ID})
    return {"ok": True}


@router.post("/Internal/{guild_id}/SyncWebhookLogs")
async def sync_webhook_logs(guild_id: str = Path(), body: dict = Body(default_factory=dict)):
    """Records an in-game command the bot ran, so the panel can attribute it."""
    if db.available():
        await db.panel_commands_col().insert_one(
            {
                "_id": new_id(),
                "guild_id": str(guild_id),
                "command": text(body.get("command")),
                "target": text(body.get("target")),
                "by": text(body.get("by")),
                "by_id": str(body.get("by_id", "")),
                "epoch": now(),
            }
        )

    broker.publish(guild_id, "commandLogged", {"command": text(body.get("command"))})
    return {"ok": True}


@router.post("/Internal/UpdatePermissionsCache/{guild_id}/{user_id}/{level}")
async def update_permissions_cache(
    guild_id: str = Path(), user_id: str = Path(), level: int = Path()
):
    """The bot tells us a member's staff level changed; drop the cached value."""
    permissions.forget_level(guild_id, user_id)
    discord.forget_member(guild_id, user_id)
    return {"ok": True}


@router.post("/Internal/{guild_id}/TriggerReminder")
async def trigger_reminder(guild_id: str = Path(), body: dict = Body(default_factory=dict)):
    broker.publish(guild_id, "reminderTriggered", {"message": text(body.get("message"))})
    return {"ok": True}


@router.post("/Internal/{guild_id}/Notify")
async def internal_notify(guild_id: str = Path(), body: dict = Body(default_factory=dict)):
    """Generic passthrough so the bot can raise any panel event by name."""
    action = text(body.get("action"))
    if not action:
        return {"ok": False, "message": "An action is required."}

    broker.publish(guild_id, action, body.get("data"))
    return {"ok": True}


@router.post("/Internal/Notifications")
async def push_notification(body: dict = Body(default_factory=dict)):
    """Creates a panel notification for a user, or for everyone when id is `0`."""
    if not db.available():
        return {"ok": False, "message": "MongoDB is not configured."}

    import datetime

    identifier = new_id()
    await db.notifications_col().insert_one(
        {
            "_id": identifier,
            "id": identifier,
            "discordId": str(body.get("discordId", "0")),
            "content": text(body.get("content")),
            "type": text(body.get("type"), "info"),
            "time": text(body.get("time")) or datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "read": False,
            "guildId": str(body.get("guildId", "")),
            "applicationId": str(body.get("applicationId", "")),
        }
    )
    return {"ok": True, "id": identifier}


@router.post("/Internal/{guild_id}/ResolveTodo/{item_id}")
async def internal_resolve_todo(
    guild_id: str = Path(), item_id: str = Path(), body: dict = Body(default_factory=dict)
):
    """A Discord alert's buttons answering a To Do item.

    The same claim and command path the panel uses, so whichever surface a
    staff member happens to be looking at, the incident is answered once.
    """
    status, message = await todo.answer(
        guild_id,
        item_id,
        text(body.get("action")),
        by_id=text(body.get("by_id")),
        by_username=text(body.get("by_username"), "a staff member"),
    )

    return {"ok": status == 200, "status": status, "message": message}


@router.get("/Internal/{guild_id}/ErlcPlayers")
async def internal_erlc_players(guild_id: str = Path()):
    """The live player list and counts, for the public API.

    Read through the same snapshot the panel uses, so the public API shares its
    cache and rate limit handling instead of calling ER:LC on its own.
    """
    try:
        body = await erlc.snapshot(guild_id)
    except ErlcUnavailable as error:
        return JSONResponse({"message": error.message}, status_code=error.status)

    players = []
    for entry in erlc.rows(body, "Players"):
        parsed = erlc.player_entry(entry)
        players.append(
            {
                "Player": text(entry.get("Player")),
                "Permission": parsed["Permission"],
                "Callsign": parsed["Callsign"],
                "Team": parsed["Team"],
            }
        )

    queue = body.get("Queue")

    return {
        "Players": players,
        "CurrentPlayers": integer(body.get("CurrentPlayers")) or len(players),
        "MaxPlayers": integer(body.get("MaxPlayers")),
        "QueueCount": len(queue) if isinstance(queue, list) else 0,
    }
