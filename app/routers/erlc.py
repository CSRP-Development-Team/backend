import logging

from fastapi import APIRouter, HTTPException, Path
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.auth import Guild, MaybeGuild, StaffGuild
from app.core.util import integer, text
from app.services import erlc, prc
from app.services.erlc import ErlcUnavailable

logger = logging.getLogger(__name__)

router = APIRouter(tags=["erlc"])


def _unavailable(error: ErlcUnavailable) -> JSONResponse:
    return JSONResponse({"message": error.message}, status_code=error.status)


@router.get("/{guild_id}/GetGroupedERLCData")
async def grouped(context: MaybeGuild, guild_id: str = Path()):
    """Live server snapshot.

    Staff get it straight away. Without a session it is only served when the
    guild has switched its public server page on, which is what the frontend's
    public `/{guildID}/server` route relies on.
    """
    if context is None:
        from app.routers.overview import overview_settings

        settings = await overview_settings(guild_id)
        if settings.get("enabled") is False:
            return JSONResponse(
                {"message": "This server does not have a public page."}, status_code=403
            )

    try:
        return await erlc.grouped(guild_id)
    except ErlcUnavailable as error:
        return _unavailable(error)


@router.get("/{guild_id}/GetERLCServerInformation")
async def server_information(context: StaffGuild):
    try:
        return await erlc.server_status(context.guild_id)
    except ErlcUnavailable as error:
        return _unavailable(error)


@router.post("/{guild_id}/GetERLCServerInformation")
async def preview_server_key(context: StaffGuild, body: dict):
    """Validates a key before it is saved, without touching stored settings."""
    key = text(body.get("serverKey")).strip()
    if not key:
        return JSONResponse({"message": "Paste a server key first."}, status_code=400)

    status, info = await prc.server_status(context.guild_id, key=key)
    if status != 200:
        message = text(info.get("message")) or "That key did not work. Check it was copied in full."
        return JSONResponse({"message": message}, status_code=400)

    queue_status, queue = await prc.request("GET", "/server/queue", context.guild_id, key=key)

    return {
        **info,
        "Queue": queue if queue_status == 200 and isinstance(queue, list) else [],
        "QueueCount": len(queue) if isinstance(queue, list) else 0,
    }


@router.post("/{guild_id}/SetERLCServerKey")
async def set_server_key(context: StaffGuild, body: dict):
    context.require(permissions.MANAGEMENT, "dashboard.game-integration.manage")

    key = text(body.get("serverKey")).strip()
    if not key:
        return JSONResponse({"message": "Paste a server key first."}, status_code=400)

    status, info = await prc.server_status(context.guild_id, key=key)
    if status != 200:
        message = text(info.get("message")) or "That key did not work."
        return JSONResponse({"message": message}, status_code=400)

    await db.server_keys_col().update_one(
        {"_id": int(context.guild_id)},
        {"$set": {"key": key, "Key": key, "ServerName": text(info.get("Name"))}},
        upsert=True,
    )
    erlc.forget(context.guild_id)

    from app.core.audit import record

    await record(
        context.guild_id,
        context.discord_id,
        context.username,
        context.level,
        "Updated the ER:LC server key",
        "/dashboard/game-integration",
        {"server": text(info.get("Name"))},
    )

    return {"ok": True, "Name": text(info.get("Name"))}


@router.get("/{guild_id}/GetERLCDiscordLink")
async def discord_link(context: Guild) -> dict:
    """`Status: 1` means the guild has a working ER:LC key attached."""
    key = await prc.server_key(context.guild_id)
    if not key:
        return {"Status": 0}

    status, _ = await prc.server_status(context.guild_id)
    return {"Status": 1 if status in (200, 422) else 0}


@router.get("/{guild_id}/GetERLCPlayers")
async def erlc_players(context: Guild):
    try:
        entries = await erlc.players(context.guild_id)
    except ErlcUnavailable as error:
        return _unavailable(error)

    players = []
    for entry in entries:
        name, user_id = erlc.split_player(entry.get("Player"))
        players.append(
            {
                "Player": text(entry.get("Player")),
                "PlayerName": name,
                "UserID": user_id,
                "Team": text(entry.get("Team"), "Civilian"),
                "Permission": text(entry.get("Permission"), "Normal"),
                "Callsign": text(entry.get("Callsign")),
            }
        )

    return {"Players": players}


@router.get("/{guild_id}/GetERLCBans")
async def erlc_bans(context: Guild):
    status, body = await prc.bans(context.guild_id)
    if status != 200:
        return _unavailable(erlc.failure(status, body))

    return {
        "Bans": [
            {"PlayerId": str(user_id), "PlayerName": str(name)}
            for user_id, name in (body or {}).items()
        ]
    }


@router.get("/{guild_id}/GetERLCVehicles")
async def erlc_vehicles(context: Guild):
    try:
        snapshot = await erlc.grouped(context.guild_id)
    except ErlcUnavailable as error:
        return _unavailable(error)
    return {"Vehicles": snapshot["Vehicles"]}


# --- log feeds --------------------------------------------------------------


@router.get("/{guild_id}/GetERLCKillLogs")
async def kill_logs(context: Guild):
    status, body = await prc.kill_logs(context.guild_id)
    if status != 200:
        return _unavailable(erlc.failure(status, {}))
    return {"KillLogs": body}


@router.get("/{guild_id}/GetERLCCommandLogs")
async def command_logs(context: Guild):
    status, body = await prc.command_logs(context.guild_id)
    if status != 200:
        return _unavailable(erlc.failure(status, {}))
    return {"CommandLogs": body}


@router.get("/{guild_id}/GetERLCModLogs")
async def mod_logs(context: Guild):
    status, body = await prc.mod_calls(context.guild_id)
    if status != 200:
        return _unavailable(erlc.failure(status, {}))
    return {"ModLogs": body}


@router.get("/{guild_id}/GetERLCJoinLogs")
async def join_logs(context: Guild):
    status, body = await prc.join_logs(context.guild_id)
    if status != 200:
        return _unavailable(erlc.failure(status, {}))
    return {"JoinLogs": body}


@router.get("/{guild_id}/GetVehicleRestrictions")
async def vehicle_restrictions(context: Guild) -> dict:
    document = await db.settings_col().find_one({"_id": int(context.guild_id)}) or {}
    restrictions = (document.get("ERLC") or {}).get("vehicle_restrictions") or {}

    return {
        "RestrictedCars": {
            "Cars": [str(entry) for entry in restrictions.get("cars") or []],
            "Enabled": restrictions.get("enabled") is True,
        }
    }
