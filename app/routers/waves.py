import logging

from fastapi import APIRouter, Body, Path
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import Guild
from app.core.events import broker
from app.core.util import integer, now, text
from app.services import botipc, inactivity as inactivity_service, shifts as shift_service, waves as wave_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["waves"])

SECTION = "shift-waves"


@router.get("/{guild_id}/GetShiftWaves")
async def list_waves(context: Guild) -> dict:
    context.require(permissions.MANAGEMENT, permissions.view_key(SECTION))

    open_wave = await wave_service.current(context.guild_id)
    live = await shift_service.find(context.guild_id) if open_wave else []

    return {
        "current": {
            **wave_service.summary(open_wave),
            "total_shifts": len(live),
            "total_seconds": sum(shift_service.elapsed(document) for document in live),
            "staff_count": len({str(document.get("UserID")) for document in live}),
        }
        if open_wave
        else None,
        "waves": [wave_service.summary(entry) for entry in await wave_service.history(context.guild_id)],
    }


@router.get("/{guild_id}/GetShiftWave/{wave_id}")
async def get_wave(context: Guild, wave_id: str = Path()) -> dict:
    context.require(permissions.MANAGEMENT, permissions.view_key(SECTION))

    document = await db.shift_waves_col().find_one({"_id": wave_id, "guild_id": context.guild_id})
    if not document:
        return JSONResponse({"message": "That wave no longer exists."}, status_code=404)

    if document.get("status") == "open":
        live = await shift_service.find(context.guild_id)
        rankings = await wave_service.rank(context.guild_id, live)
        return {
            **wave_service.summary(document),
            "rankings": rankings,
            "by_type": await wave_service.rank_by_type(context.guild_id, live),
            "total_seconds": sum(entry["seconds"] for entry in rankings),
            "total_shifts": len(live),
            "staff_count": len(rankings),
        }

    detail = wave_service.detail(document)
    detail["by_type"] = await wave_service.rank_by_type(context.guild_id, document.get("shifts") or [])

    # A closed wave keeps the names it was frozen with, but pictures change, so
    # they are read fresh. Waves frozen before pictures were stored have none.
    rankings = detail.get("rankings") or []
    profiles = await botipc.member_profiles(
        context.guild_id, user_ids=[str(entry.get("user_id")) for entry in rankings]
    )
    for entry in rankings:
        found = (profiles or {}).get(str(entry.get("user_id"))) or {}
        if found.get("avatar_url"):
            entry["avatar_url"] = found["avatar_url"]

    return detail


@router.post("/{guild_id}/ScheduleShiftWave")
async def schedule_wave(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    end_at = integer(body.get("end_at"))
    if end_at <= now():
        return JSONResponse(
            {"message": "Pick an end date and time in the future."}, status_code=400
        )

    wave = await wave_service.schedule(
        context.guild_id,
        end_at,
        integer(body.get("length")),
        context.discord_id,
        context.username,
    )

    broker.publish(context.guild_id, "shiftWave", {"scheduled": str(wave.get("_id", ""))})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Scheduled a shift wave", f"/dashboard/{SECTION}",
        {"ends": end_at, "length": integer(wave.get("length"))},
    )

    return {"ok": True, "wave": wave_service.summary(wave)}


@router.post("/{guild_id}/CloseShiftWave")
async def close_wave(context: Guild):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    open_wave = await wave_service.current(context.guild_id)
    if not open_wave:
        return JSONResponse({"message": "There is no wave running."}, status_code=404)

    closed = await wave_service.close(
        open_wave, context.discord_id, context.username, cutoff=now()
    )
    if not closed:
        return JSONResponse(
            {"message": "That wave is already closing, give it a moment."}, status_code=409
        )

    broker.publish(context.guild_id, "shiftWave", {"closed": str(closed.get("_id", ""))})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Closed a shift wave early", f"/dashboard/{SECTION}",
        {"wave": integer(closed.get("number")), "shifts": integer(closed.get("total_shifts"))},
    )

    return {"ok": True, "wave": wave_service.summary(closed)}


@router.delete("/{guild_id}/DeleteShiftWave/{wave_id}")
async def delete_wave(context: Guild, wave_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    document = await db.shift_waves_col().find_one({"_id": wave_id, "guild_id": context.guild_id})
    if not document:
        return JSONResponse({"message": "That wave no longer exists."}, status_code=404)
    if document.get("status") != "closed":
        return JSONResponse({"message": "You cannot delete the wave that is running."}, status_code=400)

    await db.shift_waves_col().delete_one({"_id": wave_id, "guild_id": context.guild_id})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Deleted a shift wave", f"/dashboard/{SECTION}",
        {"wave": integer(document.get("number"))},
    )

    return {"ok": True}


# --- inactivity points ------------------------------------------------------


@router.get("/{guild_id}/GetInactivityPoints")
async def inactivity_points(context: Guild) -> dict:
    context.require(permissions.MANAGEMENT, permissions.view_key(SECTION))

    return {"members": await inactivity_service.ledger(context.guild_id, context.level)}


@router.post("/{guild_id}/VoidInactivityPoint/{point_id}")
async def void_inactivity_point(context: Guild, point_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    notice = await inactivity_service.void(
        context.guild_id, point_id, context.discord_id, context.username
    )
    if not notice:
        return JSONResponse(
            {"message": "That point no longer exists, or is already void."}, status_code=404
        )

    broker.publish(context.guild_id, "shiftWave", {"voided": point_id})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Voided an inactivity point", f"/dashboard/{SECTION}/inactivity",
        {"member": notice.get("username"), "points": notice.get("points")},
    )

    return {"ok": True, "notice": notice}


@router.post("/{guild_id}/AddInactivityPoints/{user_id}")
async def add_inactivity_points(context: Guild, user_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    if not user_id.isdigit():
        return JSONResponse({"message": "That member could not be read."}, status_code=400)

    notice, refusal = await inactivity_service.add(
        context.guild_id, user_id, integer(body.get("count"), 1), text(body.get("reason")),
        context.discord_id, context.username, context.level,
    )
    if not notice:
        return JSONResponse({"message": refusal}, status_code=400)

    broker.publish(context.guild_id, "shiftWave", {"added": user_id})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Added inactivity points", f"/dashboard/{SECTION}/inactivity",
        {"member": notice.get("username"), "added": notice.get("added"), "reason": notice.get("reason")},
    )

    return {"ok": True, "notice": notice}


@router.post("/{guild_id}/TerminateInactivityMember/{user_id}")
async def terminate_inactivity_member(context: Guild, user_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    if not user_id.isdigit():
        return JSONResponse({"message": "That member could not be read."}, status_code=400)

    notice, refusal = await inactivity_service.terminate(
        context.guild_id, user_id, context.discord_id, context.username, context.level
    )
    if not notice:
        return JSONResponse({"message": refusal}, status_code=403)

    broker.publish(context.guild_id, "shiftWave", {"terminated": user_id})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Terminated a member for inactivity", f"/dashboard/{SECTION}/inactivity",
        {"member": notice.get("username"), "points": notice.get("points")},
    )

    return {"ok": True, "notice": notice}


@router.post("/{guild_id}/ReinstateInactivityMember/{user_id}")
async def reinstate_inactivity_member(context: Guild, user_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    if not user_id.isdigit():
        return JSONResponse({"message": "That member could not be read."}, status_code=400)

    notice, refusal = await inactivity_service.reinstate(
        context.guild_id, user_id, context.discord_id, context.username, context.level
    )
    if not notice:
        return JSONResponse({"message": refusal}, status_code=403)

    broker.publish(context.guild_id, "shiftWave", {"reinstated": user_id})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Reinstated a member terminated for inactivity", f"/dashboard/{SECTION}/inactivity",
        {"member": notice.get("username"), "roles": len(notice.get("restore_roles") or [])},
    )

    return {"ok": True, "notice": notice}
