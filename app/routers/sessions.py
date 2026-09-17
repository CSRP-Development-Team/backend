import logging

from fastapi import APIRouter, Body, Path, Query
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import Guild
from app.core.util import integer, jsonable, new_id, now, text
from app.services import botipc, erlc, settings as settings_service
from app.services.erlc import ErlcUnavailable

logger = logging.getLogger(__name__)

router = APIRouter(tags=["sessions"])

SECTION = "sessions"
UNCONFIGURED = "The sessions module has not been configured correctly yet."


async def _configured(guild_id: str) -> bool:
    stored = await settings_service.load(guild_id)
    return bool((stored.get("sessions") or {}).get("channel_id"))


async def _live_counts(guild_id: str) -> tuple[int, int]:
    try:
        snapshot = await erlc.grouped(guild_id)
    except ErlcUnavailable:
        return -1, 0
    return snapshot["CurrentPlayers"], snapshot["MaxPlayers"]


def _session(document: dict, players_in_game: int, max_players: int) -> dict:
    voted = [str(entry) for entry in document.get("voted_users") or []]

    return {
        "started": document.get("started") is True,
        "dynamic": document.get("dynamic") is True,
        "votes": integer(document.get("votes", len(voted))),
        "required_votes": integer(document.get("required_votes")),
        "voted_users": voted,
        "started_by": str(document.get("user") or document.get("started_by") or ""),
        "max_players": max_players or integer(document.get("max_players")),
        "player_counts": [integer(entry) for entry in document.get("analytics") or document.get("player_counts") or []],
        "channel_id": str(document.get("channel_id") or ""),
        "message_id": str(document.get("message_id") or ""),
        "vote_message_id": str(document.get("vote_message") or document.get("vote_message_id") or ""),
        "players_in_game": players_in_game,
        "voters_in_game": integer(document.get("voters_in_game")),
        "voters_linked": integer(document.get("voters_linked")),
    }


@router.get("/{guild_id}/GetActiveSession")
async def active_session(context: Guild) -> dict:
    document = await db.sessions_col().find_one({"_id": int(context.guild_id)})
    if not document:
        return {"session": None}

    players_in_game, max_players = await _live_counts(context.guild_id)
    return {"session": _session(document, players_in_game, max_players)}


@router.post("/{guild_id}/CreateSessionVote")
async def create_session_vote(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.ADMINISTRATOR, permissions.manage_key(SECTION))

    if not await _configured(context.guild_id):
        return JSONResponse({"message": UNCONFIGURED}, status_code=400)

    existing = await db.sessions_col().find_one({"_id": int(context.guild_id)})
    if existing:
        return JSONResponse({"message": "A session vote is already running."}, status_code=409)

    required = max(1, integer(body.get("required_votes"), 5))
    document = {
        "_id": int(context.guild_id),
        "user": context.discord_id,
        "voted_users": [],
        "started": False,
        "votes": 0,
        "required_votes": required,
        "analytics": [],
        "created_at": now(),
    }
    await db.sessions_col().insert_one(document)

    status, reply = await botipc.post(
        "/session_vote",
        {"guild_id": int(context.guild_id), "required_votes": required, "user_id": int(context.discord_id)},
    )
    if status >= 400:
        await db.sessions_col().delete_one({"_id": int(context.guild_id)})
        return JSONResponse(
            {"message": text(reply.get("detail")) or "Could not post that session vote, try again."},
            status_code=502,
        )

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Posted a session vote", f"/dashboard/{SECTION}", {"required_votes": required},
    )
    return {"ok": True}


@router.post("/{guild_id}/StartSession")
async def start_session(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.ADMINISTRATOR, permissions.manage_key(SECTION))

    if not await _configured(context.guild_id):
        return JSONResponse({"message": UNCONFIGURED}, status_code=400)

    status, reply = await botipc.post(
        "/session_start",
        {"guild_id": int(context.guild_id), "user_id": int(context.discord_id)},
    )
    if status >= 400:
        return JSONResponse(
            {"message": text(reply.get("detail")) or "Could not start that session, try again."},
            status_code=502,
        )

    await db.sessions_col().update_one(
        {"_id": int(context.guild_id)},
        {"$set": {"started": True, "started_at": now(), "user": context.discord_id}},
        upsert=True,
    )

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Started a session", f"/dashboard/{SECTION}",
    )
    return {"ok": True}


@router.post("/{guild_id}/EndSession")
async def end_session(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.ADMINISTRATOR, permissions.manage_key(SECTION))

    document = await db.sessions_col().find_one({"_id": int(context.guild_id)})
    if not document:
        return JSONResponse({"message": "There is no session running."}, status_code=404)

    status, reply = await botipc.post(
        "/session_end",
        {"guild_id": int(context.guild_id), "user_id": int(context.discord_id)},
    )
    if status >= 400:
        return JSONResponse(
            {"message": text(reply.get("detail")) or "Could not end that session, try again."},
            status_code=502,
        )

    counts = [integer(entry) for entry in document.get("analytics") or []]
    await db.session_history_col().insert_one(
        {
            "_id": new_id(),
            "guild_id": context.guild_id,
            "started_by": str(document.get("user") or ""),
            "ended_by": context.discord_id,
            "started_at": integer(document.get("started_at") or document.get("created_at")),
            "ended_at": now(),
            "votes": integer(document.get("votes")),
            "voted_users": [str(entry) for entry in document.get("voted_users") or []],
            "max_players": max(counts, default=0),
            "player_counts": counts,
            "commands": integer(document.get("commands")),
            "kills": integer(document.get("kills")),
            "joins": integer(document.get("joins")),
        }
    )
    await db.sessions_col().delete_one({"_id": int(context.guild_id)})

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Ended a session", f"/dashboard/{SECTION}",
    )
    return {"ok": True}


@router.get("/{guild_id}/GetSessionHistory")
async def session_history(context: Guild, limit: int = Query(default=50)) -> dict:
    context.require(permissions.ADMINISTRATOR, permissions.view_key(SECTION))

    cursor = (
        db.session_history_col()
        .find({"guild_id": context.guild_id})
        .sort("started_at", -1)
        .limit(max(1, min(200, limit)))
    )
    documents = await cursor.to_list(length=None)

    return {
        "history": [
            {
                "id": str(entry.get("_id", "")),
                "started_by": str(entry.get("started_by", "")),
                "ended_by": str(entry.get("ended_by", "")),
                "started_at": integer(entry.get("started_at")),
                "ended_at": integer(entry.get("ended_at")),
                "votes": integer(entry.get("votes")),
                "voted_users": [str(value) for value in entry.get("voted_users") or []],
                "max_players": integer(entry.get("max_players")),
                "player_counts": [integer(value) for value in entry.get("player_counts") or []],
                "commands": integer(entry.get("commands")),
                "kills": integer(entry.get("kills")),
                "joins": integer(entry.get("joins")),
            }
            for entry in documents
        ]
    }


@router.delete("/{guild_id}/SessionHistory/{session_id}")
async def delete_session_history(context: Guild, session_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    await db.session_history_col().delete_one({"_id": session_id, "guild_id": context.guild_id})
    return {"ok": True}
