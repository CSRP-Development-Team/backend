import logging

from fastapi import APIRouter, HTTPException, Path
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.auth import Guild, MaybeGuild, Member, StaffGuild
from app.core.util import now, text
from app.services import erlc, prc, scanner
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

    queue = info.get("Queue")
    queue = queue if isinstance(queue, list) else []

    return {**info, "Queue": queue, "QueueCount": len(queue)}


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
        parsed = erlc.player_entry(entry)
        players.append(
            {
                "Player": text(entry.get("Player")),
                "PlayerName": parsed["Name"],
                "UserID": parsed["ID"],
                "Team": parsed["Team"],
                "Permission": parsed["Permission"],
                "Callsign": parsed["Callsign"],
                "WantedStars": parsed["WantedStars"],
                "Location": parsed["Location"],
            }
        )

    return {"Players": players}


@router.get("/{guild_id}/GetERLCBans")
async def erlc_bans(context: Member):
    status, body = await prc.bans(context.guild_id)
    if status != 200:
        return _unavailable(erlc.failure(status, body))

    bans = (body or {}).items()

    # A ban appeal needs to know whether the applicant is banned, not who else
    # is, so a member sees only their own entry.
    if not context.has_access:
        link = await db.oauth2_col().find_one({"discord_id": int(context.discord_id)})
        own = str((link or {}).get("roblox_id") or "")
        bans = [(user_id, name) for user_id, name in bans if own and str(user_id) == own]

    return {
        "Bans": [
            {"PlayerId": str(user_id), "PlayerName": str(name)}
            for user_id, name in bans
        ]
    }


@router.get("/{guild_id}/GetERLCVehicles")
async def erlc_vehicles(context: Guild):
    try:
        snapshot = await erlc.grouped(context.guild_id)
    except ErlcUnavailable as error:
        return _unavailable(error)
    return {"Vehicles": snapshot["Vehicles"]}


@router.get("/{guild_id}/GetERLCPositions")
async def positions(context: Guild):
    """Where everyone is, for the live map.

    Coordinates are map units: 0,0 is the centre of the official 3121 pixel map,
    positive X right and positive Z down. Players ER:LC gave no location for are
    left out rather than drawn at the origin.
    """
    await scanner.ensure(context.guild_id)

    try:
        body = await erlc.snapshot(context.guild_id)
    except ErlcUnavailable as error:
        return _unavailable(error)

    flags = scanner.flags_for(context.guild_id)
    everyone = erlc.rows(body, "Players")
    players = []

    for entry in everyone:
        parsed = erlc.player_entry(entry)
        location = parsed["Location"]
        if not location:
            continue

        flag = flags.get(parsed["ID"])
        players.append(
            {
                "Name": parsed["Name"],
                "ID": parsed["ID"],
                "Team": parsed["Team"],
                "Permission": parsed["Permission"],
                "Callsign": parsed["Callsign"],
                "WantedStars": parsed["WantedStars"],
                "X": location["X"],
                "Z": location["Z"],
                "Postal": location["Postal"],
                "Street": location["Street"],
                "Flagged": flag is not None,
                "FlagReason": flag["reason"] if flag else "",
            }
        )

    return {
        "Players": players,
        # Everyone in game, including any ER:LC sent no location for. The map
        # uses the gap between the two to explain an empty view.
        "Total": len(everyone),
        "FetchedAt": now(),
        # False means movement flags are not being calculated yet, so the map
        # should not imply that nobody is suspicious.
        "Scanning": scanner.scanning(context.guild_id),
    }


@router.get("/{guild_id}/GetCalibration")
async def calibration(context: StaffGuild) -> dict:
    """Observed distances, so the sniper threshold can be set from real data.

    `movement` is how far a player travelled between two ticks, `kill_distance`
    is how far apart a killer and their victim were. Percentiles matter more
    than the extremes: a sniper threshold wants to sit above almost every
    ordinary kill, not above the single furthest one ever seen.
    """
    summary = {}

    for kind in ("movement", "kill_distance"):
        rows = await (
            db.calibration_col()
            .find({"guild_id": context.guild_id, "kind": kind}, {"value": 1})
            .to_list(length=20000)
        )
        values = sorted(float(row.get("value") or 0) for row in rows)

        if not values:
            summary[kind] = {"samples": 0}
            continue

        def at(fraction: float) -> float:
            index = min(len(values) - 1, int(len(values) * fraction))
            return round(values[index], 1)

        summary[kind] = {
            "samples": len(values),
            "p50": at(0.50),
            "p90": at(0.90),
            "p95": at(0.95),
            "p99": at(0.99),
            "max": round(values[-1], 1),
        }

    return summary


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
