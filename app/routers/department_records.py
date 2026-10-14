"""Department promotions, demotions, infractions and appeals.

A member's own record is theirs to see and appeal. Everybody else's needs one
of the record permissions, and acting on somebody is further limited by rank in
`department_records`. The `/Departments/Internal` route is the bot's, for the
promote, demote and infract commands in a department server.
"""

import logging

from fastapi import APIRouter, Body, Depends, Path, Query
from fastapi.responses import JSONResponse

from app.core.auth import CurrentUser, require_static_token
from app.core.util import text
from app.services import department_records as records
from app.services import department_shifts as shifts
from app.services import departments

logger = logging.getLogger(__name__)

router = APIRouter(tags=["departments"])
internal = APIRouter(tags=["departments"], dependencies=[Depends(require_static_token)])

MANAGERS = ("promotions.manage", "infractions.manage", "appeals.manage")


def _missing() -> JSONResponse:
    return JSONResponse({"message": "That department no longer exists."}, status_code=404)


def _refused() -> JSONResponse:
    return JSONResponse({"message": "You do not have permission to do that."}, status_code=403)


def _failed(error: Exception) -> JSONResponse:
    return JSONResponse({"message": str(error)}, status_code=400)


async def _open(department_id: str, discord_id: str) -> tuple[dict | None, set[str]]:
    document = await departments.find(department_id)
    if not document:
        return None, set()
    return document, await departments.access(document, discord_id)


def _choices(document: dict, ranks: list[dict]) -> dict:
    return {
        "ranks": [{"id": text(rank.get("id")), "name": text(rank.get("name"))} for rank in ranks],
        "types": [{"id": entry["id"], "name": entry["name"]} for entry in records.settings(document)["types"]],
    }


async def _with_people(document: dict, entries: list[dict]) -> list[dict]:
    ids = {text(entry.get("user_id")) for entry in entries}
    ids |= {text(entry.get("issued_by")) for entry in entries}
    people = await shifts.roster(document, sorted(entry for entry in ids if entry))
    rows = []
    for entry in entries:
        person = people.get(text(entry.get("user_id"))) or {}
        issuer = people.get(text(entry.get("issued_by"))) or {}
        rows.append(
            {
                **records.serialise(entry),
                "name": person.get("name") or "Unknown member",
                "avatar_url": person.get("avatar_url") or "",
                "issued_by_name": issuer.get("name") or "Unknown member",
            }
        )
    return rows


# --- a member ----------------------------------------------------------------


@router.get("/Departments/{department_id}/Member/{user_id}")
async def member_record(user: CurrentUser, department_id: str = Path(), user_id: str = Path()):
    document, held = await _open(department_id, user.discord_id)
    if not document:
        return _missing()
    if "department.view" not in held:
        return _refused()
    if user_id != user.discord_id and not held & set(MANAGERS):
        return _refused()

    people = await shifts.roster(document, [user_id])
    person = people.get(user_id)
    if not person:
        return JSONResponse({"message": "That member is not part of this department."}, status_code=404)

    entries = await records.for_member(text(document.get("_id")), user_id)
    allowed = await records.allowed_ranks(document, user.discord_id) if "promotions.manage" in held else []
    return {
        "member": person,
        "records": await _with_people(document, entries),
        "permissions": sorted(held),
        **_choices(document, allowed),
    }


@router.post("/Departments/{department_id}/Member/{user_id}/Rank")
async def member_rank(
    user: CurrentUser, department_id: str = Path(), user_id: str = Path(), body: dict = Body(default_factory=dict)
):
    document, held = await _open(department_id, user.discord_id)
    if not document:
        return _missing()
    if "promotions.manage" not in held:
        return _refused()

    try:
        record = await records.change_rank(document, user.discord_id, user_id, text(body.get("rank_id")), body.get("reason"))
    except records.RecordError as error:
        return _failed(error)
    return {"ok": True, "record": records.serialise(record)}


@router.post("/Departments/{department_id}/Member/{user_id}/Infract")
async def member_infract(
    user: CurrentUser, department_id: str = Path(), user_id: str = Path(), body: dict = Body(default_factory=dict)
):
    document, held = await _open(department_id, user.discord_id)
    if not document:
        return _missing()
    if "infractions.manage" not in held:
        return _refused()

    try:
        record = await records.infract(document, user.discord_id, user_id, text(body.get("type_id")), body.get("reason"))
    except records.RecordError as error:
        return _failed(error)
    return {"ok": True, "record": records.serialise(record)}


# --- a record ----------------------------------------------------------------


@router.post("/Departments/{department_id}/Records/{record_id}/{action}")
async def record_action(
    user: CurrentUser,
    department_id: str = Path(),
    record_id: str = Path(),
    action: str = Path(),
    body: dict = Body(default_factory=dict),
):
    document, held = await _open(department_id, user.discord_id)
    if not document:
        return _missing()

    action = action.lower()
    needs = {"revoke": "infractions.manage", "appeal": "department.view", "decide": "appeals.manage"}.get(action)
    if not needs:
        return JSONResponse({"message": "Unknown action."}, status_code=400)
    if needs not in held:
        return _refused()

    try:
        if action == "revoke":
            record = await records.revoke(document, user.discord_id, record_id, body.get("reason"))
        elif action == "appeal":
            record = await records.appeal(document, user.discord_id, record_id, body.get("reason"))
        else:
            record = await records.decide(
                document, user.discord_id, record_id, bool(body.get("accept")), body.get("reason")
            )
    except records.RecordError as error:
        return _failed(error)
    return {"ok": True, "record": records.serialise(record)}


@router.get("/Departments/{department_id}/Records")
async def record_feed(user: CurrentUser, department_id: str = Path(), before: int = Query(default=0)):
    document, held = await _open(department_id, user.discord_id)
    if not document:
        return _missing()
    if not held & set(MANAGERS):
        return _refused()

    department_id = text(document.get("_id"))
    entries = await records.recent(department_id, max(0, before))
    appeals = await records.pending_appeals(department_id) if "appeals.manage" in held else []
    return {
        "records": await _with_people(document, entries),
        "appeals": await _with_people(document, appeals),
        "permissions": sorted(held),
    }


# --- the bot -----------------------------------------------------------------


@internal.post("/Departments/Internal/RecordAction")
async def bot_record(body: dict = Body(default_factory=dict)):
    """Promote, demote and infract in a department server.

    `action` is `options` (the ranks and types the member may use, for
    autocomplete), `promote`, `demote` or `infract`. Access is decided here,
    never by the bot.
    """
    guild_id = text(body.get("guild_id"))
    user_id = text(body.get("user_id"))
    target_id = text(body.get("target_id"))
    action = text(body.get("action")).lower()

    department_id = await departments.department_of_server(guild_id)
    document = await departments.find(department_id) if department_id else None
    if not document or not user_id.isdigit():
        return JSONResponse({"message": "This server is not a department server."}, status_code=404)

    held = await departments.access(document, user_id)
    if action == "options":
        allowed = await records.allowed_ranks(document, user_id) if "promotions.manage" in held else []
        choices = _choices(document, allowed)
        if "infractions.manage" not in held:
            choices["types"] = []
        return choices

    needs = "infractions.manage" if action == "infract" else "promotions.manage"
    if needs not in held:
        return JSONResponse({"message": "You do not have permission to do that."}, status_code=403)
    if not target_id.isdigit():
        return JSONResponse({"message": "Pick a member."}, status_code=400)

    try:
        if action == "infract":
            record = await records.infract(document, user_id, target_id, text(body.get("type_id")), body.get("reason"))
        elif action == "demote" and not text(body.get("rank_id")):
            record = await records.change_rank(document, user_id, target_id, "down", body.get("reason"))
        elif action in ("promote", "demote"):
            record = await records.change_rank(document, user_id, target_id, text(body.get("rank_id")), body.get("reason"))
        else:
            return JSONResponse({"message": "Unknown action."}, status_code=400)
    except records.RecordError as error:
        return JSONResponse({"message": str(error)}, status_code=400)

    return {
        "ok": True,
        "record": records.serialise(record),
        "department": {"name": text(document.get("name")), "colour": text(document.get("colour"))},
    }

