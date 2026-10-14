"""Departments in game, for the main mod panel and the department site.

The main panel gets every department's on duty members and a tag for each
player who is a department member. The department site's Live tab gets its own
members in game and the players on its team, with positions for the map, and
needs `live.view`.
"""

import logging

from fastapi import APIRouter, Path
from fastapi.responses import JSONResponse

from app.core.auth import CurrentUser, Guild
from app.core.util import text
from app.services import department_live as live
from app.services import departments, erlc
from app.services.erlc import ErlcUnavailable

logger = logging.getLogger(__name__)

router = APIRouter(tags=["departments"])


async def _players(guild_id: str) -> tuple[list[dict], str, int]:
    """The players in game, or none with the reason and the status ER:LC gave."""
    try:
        body = await erlc.snapshot(guild_id)
    except ErlcUnavailable as error:
        return [], error.message, error.status
    return [erlc.player_entry(entry) for entry in erlc.rows(body, "Players")], "", 200


@router.get("/{guild_id}/GetDepartmentsLive")
async def panel_departments(context: Guild):
    players, message, status = await _players(context.guild_id)
    found = await live.for_panel(context.guild_id, players)
    return {**found, "message": message, "status": status}


@router.get("/Departments/{department_id}/Live")
async def department_live(user: CurrentUser, department_id: str = Path()):
    document = await departments.find(department_id)
    if not document:
        return JSONResponse({"message": "That department no longer exists."}, status_code=404)
    held = await departments.access(document, user.discord_id)
    if "live.view" not in held:
        return JSONResponse({"message": "You do not have permission to do that."}, status_code=403)

    players, message, status = await _players(text(document.get("main_guild_id")))
    found = await live.for_department(document, players)

    rows = []
    for entry in found["players"]:
        player = entry["player"]
        location = player.get("Location") or {}
        rows.append(
            {
                "id": player["ID"],
                "name": player["Name"],
                "team": player["Team"],
                "permission": player["Permission"],
                "callsign": player["Callsign"],
                "wanted_stars": player["WantedStars"],
                "placed": bool(location),
                "x": location.get("X", 0),
                "z": location.get("Z", 0),
                "postal": location.get("Postal", ""),
                "street": location.get("Street", ""),
                "member": entry["member"],
            }
        )

    return {
        "team": found["department"]["team"],
        "players": rows,
        "on_duty": found["on_duty"],
        "total": len(players),
        "message": message,
        "status": status,
        "permissions": sorted(held),
    }
