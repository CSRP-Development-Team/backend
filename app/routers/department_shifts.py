"""Department shifts and callsigns.

Everything here is a department member acting in their own department, with
what they may do decided by `departments.access`. The `/Departments/Internal`
routes are the bot's, for the duty command in a department server, and carry
the shared static token with the member's id instead of a session.
"""

import logging

from fastapi import APIRouter, Body, Depends, Path, Query
from fastapi.responses import JSONResponse

from app.core.auth import CurrentUser, require_static_token
from app.core.util import integer, text
from app.services import department_deployments as deployments
from app.services import department_loas as loas
from app.services import department_shifts as shifts
from app.services import departments, discord

logger = logging.getLogger(__name__)

router = APIRouter(tags=["departments"])
internal = APIRouter(tags=["departments"], dependencies=[Depends(require_static_token)])


def _missing() -> JSONResponse:
    return JSONResponse({"message": "That department no longer exists."}, status_code=404)


def _refused() -> JSONResponse:
    return JSONResponse({"message": "You do not have permission to do that."}, status_code=403)


def _failed(error: Exception) -> JSONResponse:
    return JSONResponse({"message": str(error)}, status_code=400)


async def _open(department_id: str, discord_id: str, needs: str) -> tuple[dict | None, set[str], JSONResponse | None]:
    document = await departments.find(department_id)
    if not document:
        return None, set(), _missing()
    held = await departments.access(document, discord_id)
    if needs not in held:
        return None, held, _refused()
    return document, held, None


def _type_choices(entries: list[dict]) -> list[dict]:
    return [{"id": entry["id"], "name": entry["name"]} for entry in entries]


async def _state(document: dict, user_id: str, held: set[str]) -> dict:
    """What the duty controls need: your shift, your week and your shift types."""
    department_id = text(document.get("_id"))
    config = shifts.settings(document)
    begin, finish = shifts.week(config)
    mine = (await shifts.totals(department_id, begin, finish)).get(user_id) or {"seconds": 0, "shifts": 0}
    current = await shifts.active(department_id, user_id)
    roles = await shifts.member_roles(document, user_id)
    usable = shifts.usable_types(config, roles) if config["types"] else []
    return {
        "active": shifts.serialise(current) if current else None,
        "week_seconds": mine["seconds"],
        "week_shifts": mine["shifts"],
        "quota": shifts.quotas(document, roles)["quota"],
        "week_start": begin,
        "week_end": finish,
        "types": _type_choices(usable),
        "needs_type": bool(config["types"]),
        "callsign": await shifts.callsign_of(department_id, user_id),
        "can_use": "shifts.use" in held,
    }


async def _on_duty(document: dict) -> list[dict]:
    running = await shifts.all_active(text(document.get("_id")))
    people = await shifts.roster(document, [text(entry.get("user_id")) for entry in running])
    rows = []
    for shift in running:
        person = people.get(text(shift.get("user_id"))) or {}
        rows.append(
            {
                **shifts.serialise(shift),
                "name": person.get("name") or "Unknown member",
                "avatar_url": person.get("avatar_url") or "",
                "rank_name": person.get("rank_name") or "",
                "callsign": person.get("callsign") or text(shift.get("callsign")),
            }
        )
    return rows


async def _do(document: dict, user_id: str, action: str, type_id: str, by: str) -> None:
    if action == "start":
        await shifts.start(document, user_id, type_id, by)
    elif action == "break":
        await shifts.toggle_break(document, user_id, by)
    elif action == "end":
        await shifts.end(document, user_id, by)
    else:
        raise shifts.ShiftError("Unknown action.")


# --- shifts ------------------------------------------------------------------


@router.get("/Departments/{department_id}/Shifts")
async def shift_overview(user: CurrentUser, department_id: str = Path()):
    document, held, refused = await _open(department_id, user.discord_id, "department.view")
    if refused:
        return refused

    return {
        "me": await _state(document, user.discord_id, held),
        "active": await _on_duty(document),
        "permissions": sorted(held),
    }


@router.post("/Departments/{department_id}/Shifts/{action}")
async def shift_action(
    user: CurrentUser,
    department_id: str = Path(),
    action: str = Path(),
    body: dict = Body(default_factory=dict),
):
    document, held, refused = await _open(department_id, user.discord_id, "shifts.use")
    if refused:
        return refused

    try:
        await _do(document, user.discord_id, action.lower(), text(body.get("type_id")), user.discord_id)
    except shifts.ShiftError as error:
        return _failed(error)
    return {"ok": True, "me": await _state(document, user.discord_id, held)}


async def _week_board(document: dict, offset: int) -> dict:
    """Every member's time and deployments for one week, most time first."""
    department_id = text(document.get("_id"))
    config = shifts.settings(document)
    begin, finish = shifts.week(config, max(0, min(offset, 520)))
    found = await shifts.totals(department_id, begin, finish)
    deployed = await deployments.totals(department_id, begin, finish)
    targets = deployments.settings(document)
    by_rank = any(
        isinstance(rank, dict) and any(rank.get(key) is not None for key in departments.RANK_QUOTAS)
        for rank in document.get("ranks") or []
    )
    running = {text(entry.get("user_id")) for entry in await shifts.all_active(department_id)}
    away = await loas.on_leave(department_id, begin, finish)
    people = await shifts.roster(document, sorted(set(found) | set(deployed) | away))

    rows = []
    for user_id, person in people.items():
        total = found.get(user_id) or {"seconds": 0, "shifts": 0}
        counted = deployed.get(user_id) or {"hosted": 0, "attended": 0}
        roles = set(person.get("roles") or [])
        can_host = "deployments.host" in departments.granted_by_roles(document, roles)
        owed = shifts.quotas(document, roles)
        if user_id in away:
            owed = {key: 0 for key in owed}
        goals = [
            (owed["quota"], total["seconds"]),
            (owed["host_quota"] if can_host else 0, counted["hosted"]),
            (owed["attend_quota"], counted["attended"]),
        ]
        rows.append(
            {
                "user_id": user_id,
                "name": person["name"] or "Unknown member",
                "username": person["username"],
                "avatar_url": person["avatar_url"],
                "rank_name": person["rank_name"],
                "rank_index": person["rank_index"],
                "callsign": person["callsign"],
                "seconds": total["seconds"],
                "shifts": total["shifts"],
                "hosted": counted["hosted"],
                "can_host": can_host,
                "attended": counted["attended"],
                "quota": owed["quota"],
                "host_quota": owed["host_quota"] if can_host else 0,
                "attend_quota": owed["attend_quota"],
                "met_quota": any(goal for goal, _ in goals) and all(value >= goal for goal, value in goals),
                "on_duty": user_id in running,
                "on_leave": user_id in away,
            }
        )
    rows.sort(key=lambda row: (-row["seconds"], row["rank_index"], row["name"].lower()))

    return {
        "week_start": begin,
        "week_end": finish,
        "quota": config["quota"],
        "host_quota": targets["host_quota"],
        "attend_quota": targets["attend_quota"],
        "by_rank": by_rank,
        "rows": rows,
    }


@router.get("/Departments/{department_id}/Week")
async def shift_week(user: CurrentUser, department_id: str = Path(), offset: int = Query(default=0)):
    document, held, refused = await _open(department_id, user.discord_id, "department.view")
    if refused:
        return refused

    return {**await _week_board(document, offset), "permissions": sorted(held)}


@router.get("/Departments/{department_id}/History/{user_id}")
async def shift_history(
    user: CurrentUser,
    department_id: str = Path(),
    user_id: str = Path(),
    offset: int = Query(default=0),
):
    document, held, refused = await _open(department_id, user.discord_id, "department.view")
    if refused:
        return refused
    if user_id != user.discord_id and "shifts.manage" not in held:
        return _refused()

    config = shifts.settings(document)
    begin, finish = shifts.week(config, max(0, min(offset, 520)))
    entries = await shifts.history(text(document.get("_id")), user_id, begin, finish)
    return {"week_start": begin, "week_end": finish, "shifts": [shifts.serialise(entry) for entry in entries]}


@router.post("/Departments/{department_id}/Manage")
async def manage_shift(user: CurrentUser, department_id: str = Path(), body: dict = Body(default_factory=dict)):
    document, _, refused = await _open(department_id, user.discord_id, "shifts.manage")
    if refused:
        return refused

    action = text(body.get("action")).lower()
    target = text(body.get("user_id"))
    if action != "void" and not target.isdigit():
        return JSONResponse({"message": "Pick a member."}, status_code=400)

    try:
        if action == "start":
            await shifts.start(document, target, text(body.get("type_id")), user.discord_id, forced=True)
        elif action in ("break", "end"):
            await _do(document, target, action, "", user.discord_id)
        elif action == "adjust":
            await shifts.adjust(document, target, integer(body.get("seconds")), user.discord_id)
        elif action == "void":
            await shifts.void(document, text(body.get("shift_id")), user.discord_id)
        else:
            return JSONResponse({"message": "Unknown action."}, status_code=400)
    except shifts.ShiftError as error:
        return _failed(error)
    return {"ok": True}


# --- members and callsigns ---------------------------------------------------


@router.get("/Departments/{department_id}/Members")
async def department_members(user: CurrentUser, department_id: str = Path()):
    document, held, refused = await _open(department_id, user.discord_id, "department.view")
    if refused:
        return refused

    people = await shifts.roster(document)
    rows = sorted(people.values(), key=lambda row: (row["rank_index"], row["name"].lower()))
    return {"members": rows, "permissions": sorted(held)}


@router.put("/Departments/{department_id}/Members/{user_id}/Callsign")
async def assign_callsign(
    user: CurrentUser,
    department_id: str = Path(),
    user_id: str = Path(),
    body: dict = Body(default_factory=dict),
):
    document, _, refused = await _open(department_id, user.discord_id, "callsigns.manage")
    if refused:
        return refused
    if not user_id.isdigit():
        return JSONResponse({"message": "Pick a member."}, status_code=400)

    try:
        await shifts.set_callsign(text(document.get("_id")), user_id, text(body.get("callsign")), user.discord_id)
    except ValueError as error:
        return _failed(error)
    return {"ok": True}


@router.post("/Departments/{department_id}/Members/{user_id}/Deny")
async def deny_callsign(user: CurrentUser, department_id: str = Path(), user_id: str = Path()):
    document, _, refused = await _open(department_id, user.discord_id, "callsigns.manage")
    if refused:
        return refused

    await shifts.deny_request(text(document.get("_id")), user_id)
    return {"ok": True}


@router.post("/Departments/{department_id}/Callsign")
async def request_callsign(user: CurrentUser, department_id: str = Path(), body: dict = Body(default_factory=dict)):
    document, _, refused = await _open(department_id, user.discord_id, "department.view")
    if refused:
        return refused

    try:
        await shifts.request_callsign(text(document.get("_id")), user.discord_id, text(body.get("callsign")))
    except ValueError as error:
        return _failed(error)
    return {"ok": True}


@router.get("/Departments/{department_id}/Channels")
async def department_channels(user: CurrentUser, department_id: str = Path()):
    document, _, refused = await _open(department_id, user.discord_id, "settings.manage")
    if refused:
        return refused

    guild_id = text(document.get("guild_id"))
    channels = await discord.get_channels(guild_id) if guild_id else []
    return {
        "channels": [
            {"id": str(channel.get("id")), "name": text(channel.get("name")), "position": integer(channel.get("position"))}
            for channel in sorted(channels or [], key=lambda entry: integer(entry.get("position")))
            if integer(channel.get("type")) in (0, 5)
        ]
    }


# --- the bot -----------------------------------------------------------------


@internal.post("/Departments/Internal/Duty")
async def bot_duty(body: dict = Body(default_factory=dict)):
    """The duty command in a department server.

    `action` is `status`, `start`, `break`, `end`, `online` or `leaderboard`. A member without
    the permission is refused here too, so the bot never decides access itself.
    """
    guild_id = text(body.get("guild_id"))
    user_id = text(body.get("user_id"))
    action = text(body.get("action")).lower() or "status"

    department_id = await departments.department_of_server(guild_id)
    document = await departments.find(department_id) if department_id else None
    if not document or not user_id.isdigit():
        return JSONResponse({"message": "This server is not a department server."}, status_code=404)

    held = await departments.access(document, user_id)
    if "department.view" not in held:
        return JSONResponse({"message": "You are not a member of this department."}, status_code=403)

    payload = {
        "department": {
            "id": text(document.get("_id")),
            "name": text(document.get("name")),
            "short_name": text(document.get("short_name")),
            "colour": text(document.get("colour")),
        },
        "permissions": sorted(held),
    }

    if action == "online":
        return {**payload, "active": await _on_duty(document)}

    if action == "leaderboard":
        return {**payload, **await _week_board(document, integer(body.get("offset")))}

    if action != "status":
        if "shifts.use" not in held:
            return JSONResponse({"message": "You cannot go on duty in this department."}, status_code=403)
        try:
            await _do(document, user_id, action, text(body.get("type_id")), user_id)
        except shifts.ShiftError as error:
            return JSONResponse({**payload, "message": str(error)}, status_code=400)

    return {**payload, "me": await _state(document, user_id, held)}
