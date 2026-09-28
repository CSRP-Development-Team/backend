import logging

from fastapi import APIRouter, Body, Path, Query
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import Guild, Member
from app.core.events import broker
from app.core.util import integer, new_id, now, text
from app.services import botipc, discord, quota as quota_service, settings as settings_service, shifts as shift_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["staff"])

SECTION = "staff-management"


def _infraction(document: dict) -> dict:
    return {
        "id": str(document.get("_id", "")),
        "user_id": str(document.get("user_id", "")),
        "username": text(document.get("username")),
        "type": text(document.get("type")),
        "reason": text(document.get("reason")),
        "issuer_id": str(document.get("moderator_id", "")),
        "issuer_username": text(document.get("issuer_username")),
        "timestamp": integer(document.get("epoch")),
        "escalated": document.get("escalated") is True,
        "revoked": document.get("revoked") is True,
        "revoked_at": integer(document.get("revoked_at")),
    }


# --- infractions ------------------------------------------------------------


@router.get("/{guild_id}/Infractions")
async def list_infractions(context: Guild) -> dict:
    context.require(permissions.ADMINISTRATOR, permissions.view_key(SECTION))

    cursor = db.infractions_col().find({"guild_id": int(context.guild_id)}).sort("epoch", -1).limit(500)
    documents = await cursor.to_list(length=500)
    return {"data": [_infraction(entry) for entry in documents]}


@router.get("/{guild_id}/Infractions/{infraction_id}")
async def get_infraction(context: Guild, infraction_id: str = Path()) -> dict:
    context.require(permissions.ADMINISTRATOR, permissions.view_key(SECTION))

    document = await db.infractions_col().find_one(
        {"_id": infraction_id, "guild_id": int(context.guild_id)}
    )
    if not document:
        return JSONResponse({"message": "That infraction no longer exists."}, status_code=404)
    return {"infraction": _infraction(document)}


@router.patch("/{guild_id}/Infractions/{infraction_id}/Revoke")
async def revoke_infraction(context: Guild, infraction_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    result = await db.infractions_col().update_one(
        {"_id": infraction_id, "guild_id": int(context.guild_id)},
        {"$set": {"revoked": True, "revoked_at": now(), "revoked_by": int(context.discord_id)}},
    )
    if not result.matched_count:
        return JSONResponse({"message": "That infraction no longer exists."}, status_code=404)

    # The bot restores any roles the infraction removed.
    await botipc.notify(
        "/revoke_infraction",
        {"guild_id": int(context.guild_id), "infraction_id": infraction_id},
    )
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Revoked an infraction", f"/dashboard/{SECTION}", {"id": infraction_id},
    )
    return {"ok": True}


@router.patch("/{guild_id}/Infractions/{infraction_id}")
async def edit_infraction(context: Guild, infraction_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    patch = {}
    if text(body.get("type")):
        patch["type"] = text(body.get("type"))
    if text(body.get("reason")):
        patch["reason"] = text(body.get("reason"))

    if not patch:
        return JSONResponse({"message": "Nothing to change."}, status_code=400)

    result = await db.infractions_col().update_one(
        {"_id": infraction_id, "guild_id": int(context.guild_id)}, {"$set": patch}
    )
    if not result.matched_count:
        return JSONResponse({"message": "That infraction no longer exists."}, status_code=404)

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Edited an infraction", f"/dashboard/{SECTION}", {"id": infraction_id, **patch},
    )
    return {"ok": True}


@router.delete("/{guild_id}/Infractions/{infraction_id}")
async def delete_infraction(context: Guild, infraction_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    await db.infractions_col().delete_one({"_id": infraction_id, "guild_id": int(context.guild_id)})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Deleted an infraction", f"/dashboard/{SECTION}", {"id": infraction_id},
    )
    return {"ok": True}


@router.post("/{guild_id}/CreateInfraction")
async def create_infraction(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    user_id = str(body.get("user_id") or "").strip()
    infraction_type = text(body.get("type")).strip()
    reason = text(body.get("reason")).strip()

    if not user_id or not infraction_type:
        return JSONResponse({"message": "Pick a member and an infraction type."}, status_code=400)

    document = {
        "_id": new_id(),
        "guild_id": int(context.guild_id),
        "user_id": int(user_id) if user_id.isdigit() else user_id,
        "username": text(body.get("username")),
        "type": infraction_type,
        "reason": reason or "No reason given",
        "moderator_id": int(context.discord_id),
        "issuer_username": text(body.get("issuer_username"), context.username),
        "epoch": now(),
        "escalated": False,
        "revoked": False,
    }
    await db.infractions_col().insert_one(document)

    # Role changes and notifications need the gateway, so the bot applies them.
    status, reply = await botipc.post(
        "/issue_infraction",
        {
            "guild_id": int(context.guild_id),
            "infraction_id": document["_id"],
            "user_id": int(user_id) if user_id.isdigit() else user_id,
            "type": infraction_type,
            "reason": document["reason"],
            "issuer_id": int(context.discord_id),
        },
    )
    if status >= 400:
        logger.warning("Bot could not apply infraction %s: %s", document["_id"], reply)

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        f"Issued a {infraction_type}", f"/dashboard/{SECTION}",
        {"user_id": user_id, "reason": document["reason"]},
    )

    return {"ok": True, "id": document["_id"]}


@router.get("/{guild_id}/{user_id}/Infractions")
async def user_infractions(context: Guild, user_id: str = Path()) -> dict:
    context.require(permissions.ADMINISTRATOR, permissions.view_key(SECTION))

    cursor = db.infractions_col().find(
        {"guild_id": int(context.guild_id), "user_id": int(user_id)}
    ).sort("epoch", -1)
    documents = await cursor.to_list(length=None)
    return {"infractions": [_infraction(entry) for entry in documents]}


# --- infraction waves -------------------------------------------------------


async def _wave_preview(guild_id: str, period: int, omit_loas: bool, infraction_type: str) -> dict:
    stored = await settings_service.load(guild_id)
    shift_settings = stored.get("shift_management") or {}

    window = period if period > 0 else 7 * 86_400
    period_end = now()
    period_start = period_end - window

    documents = await shift_service.find(
        guild_id, StartEpoch={"$gte": period_start}
    )

    worked: dict[str, int] = {}
    for document in documents:
        user_id = str(document.get("UserID"))
        worked[user_id] = worked.get(user_id, 0) + shift_service.elapsed(document)

    on_leave: set[str] = set()
    if omit_loas and db.available():
        cursor = db.loas_col().find(
            {"Guild": int(guild_id), "Accepted": True, "Expiry": {"$gte": period_end}}
        )
        async for entry in cursor:
            on_leave.add(str(entry.get("UserID")))

    staff_role_ids = {str(entry) for entry in shift_settings.get("role") or []}
    members = await discord.list_members(guild_id)

    users = []
    below = 0
    above = 0
    skipped = 0

    for member in members:
        user = member.get("user") or {}
        if user.get("bot"):
            continue

        member_roles = {str(entry) for entry in member.get("roles", [])}
        level = await permissions.level_for(guild_id, str(user.get("id")))
        if level <= 0 and not (staff_role_ids and member_roles & staff_role_ids):
            continue

        user_id = str(user.get("id"))
        quota = quota_service.resolve(shift_settings, member_roles)

        shift_time = worked.get(user_id, 0)
        met = shift_time >= quota

        if user_id in on_leave:
            skipped += 1
            continue
        if met:
            above += 1
        else:
            below += 1

        users.append(
            {
                "user_id": user_id,
                "username": user.get("global_name") or user.get("username") or "Unknown member",
                "rank": {3: "Management", 2: "Administrator", 1: "Moderator"}.get(level, "Staff"),
                "shift_time": shift_time,
                "required_quota": quota,
                "met_quota": met,
                "infraction_type": infraction_type,
                "skipped_loa": False,
            }
        )

    users.sort(key=lambda entry: entry["shift_time"])

    return {
        "preview": {
            "total_users": len(users) + skipped,
            "users_below_quota": below,
            "users_above_quota": above,
            "users_skipped_loa": skipped,
            "period_start": period_start,
            "period_end": period_end,
        },
        "users": users,
    }


@router.post("/{guild_id}/InfractionWavePremortem")
async def wave_premortem(context: Guild, body: dict = Body(default_factory=dict)) -> dict:
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    return await _wave_preview(
        context.guild_id,
        integer(body.get("period")),
        body.get("omit_loas") is True,
        text(body.get("infract_type")),
    )


@router.post("/{guild_id}/StartInfractionWave")
async def start_wave(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    infraction_type = text(body.get("infract_type"))
    preview = await _wave_preview(
        context.guild_id, integer(body.get("period")), body.get("omit_loas") is True, infraction_type
    )

    violators = [entry for entry in preview["users"] if not entry["met_quota"]]
    issued = 0

    for entry in violators:
        document = {
            "_id": new_id(),
            "guild_id": int(context.guild_id),
            "user_id": int(entry["user_id"]),
            "username": entry["username"],
            "type": infraction_type,
            "reason": f"Did not meet the activity quota between the wave period.",
            "moderator_id": int(context.discord_id),
            "issuer_username": context.username,
            "epoch": now(),
            "escalated": False,
            "revoked": False,
            "wave": True,
        }
        await db.infractions_col().insert_one(document)
        issued += 1

    await botipc.notify(
        "/start_infraction_wave",
        {
            "guild_id": int(context.guild_id),
            "type": infraction_type,
            "user_ids": [int(entry["user_id"]) for entry in violators],
            "issuer_id": int(context.discord_id),
        },
    )

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Started an infraction wave", f"/dashboard/{SECTION}/activity-waves",
        {"type": infraction_type, "issued": issued},
    )

    return {"ok": True, "issued": issued}


# --- shifts -----------------------------------------------------------------


@router.get("/{guild_id}/GetServerShifts")
async def server_shifts(context: Guild) -> dict:
    context.require(permissions.ADMINISTRATOR, permissions.view_key(SECTION))

    documents = await shift_service.find(context.guild_id)
    return {"Shifts": await shift_service.decorate(context.guild_id, documents)}


@router.get("/{guild_id}/GetActiveShifts")
async def active_shifts(context: Guild) -> dict:
    documents = await shift_service.find(context.guild_id, EndEpoch=0)
    return {"Shifts": await shift_service.decorate(context.guild_id, documents)}


@router.get("/{guild_id}/CheckUserActiveShift")
async def check_active_shift(context: Guild) -> dict:
    document = await shift_service.active_shift(context.guild_id, context.discord_id)
    if not document:
        return {"Active": False, "Shift": None}

    shifts = await shift_service.decorate(context.guild_id, [document])
    return {"Active": True, "Shift": shifts[0]}


@router.get("/{guild_id}/{user_id}/GetUserShifts")
async def user_shifts(context: Guild, user_id: str = Path()) -> dict:
    if user_id != context.discord_id:
        context.require(permissions.ADMINISTRATOR, permissions.view_key(SECTION))

    documents = await shift_service.find(context.guild_id, UserID=int(user_id))
    return {"Shifts": await shift_service.decorate(context.guild_id, documents)}


@router.get("/{guild_id}/{user_id}/GetUserRoles")
async def user_roles(context: Member, user_id: str = Path()) -> dict:
    # An applicant's own roles decide whether they may apply, so members may
    # read theirs. Anybody else's stays with those the staff gate let in.
    if user_id != context.discord_id and not context.has_access:
        return JSONResponse({"message": "You do not have access to that server."}, status_code=403)

    member = await discord.get_member(context.guild_id, user_id)
    if not member:
        return {"username": "", "roles": []}

    user = member.get("user") or {}
    return {
        "username": user.get("global_name") or user.get("username") or "",
        "roles": [str(entry) for entry in member.get("roles", [])],
    }


@router.get("/{guild_id}/GetServerShiftTypes")
async def shift_types(context: Guild) -> dict:
    # Only the types this member may actually start, so the panel cannot offer
    # one that the start would then refuse.
    stored = await settings_service.load(context.guild_id)
    names = shift_service.type_names(stored)

    allowed = [
        name
        for name in names
        if await shift_service.may_use(context.guild_id, context.discord_id, stored, name)
    ]

    return {"ShiftTypes": allowed or (["Default"] if not names else [])}


@router.post("/{guild_id}/AddTime/{shift_id}")
async def add_time(context: Guild, shift_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    seconds = max(0, integer(body.get("seconds")))
    result = await db.shifts_col().update_one(
        {"_id": shift_service.identifier(shift_id), "Guild": int(context.guild_id)},
        {"$inc": {"AddedTime": seconds}},
    )
    if not result.matched_count:
        return JSONResponse({"message": "That shift no longer exists."}, status_code=404)

    broker.publish(context.guild_id, "startShift", {"id": shift_id})
    return {"ok": True}


@router.post("/{guild_id}/RemoveTime/{shift_id}")
async def remove_time(context: Guild, shift_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    seconds = max(0, integer(body.get("seconds")))
    result = await db.shifts_col().update_one(
        {"_id": shift_service.identifier(shift_id), "Guild": int(context.guild_id)},
        {"$inc": {"RemovedTime": seconds}},
    )
    if not result.matched_count:
        return JSONResponse({"message": "That shift no longer exists."}, status_code=404)

    broker.publish(context.guild_id, "startShift", {"id": shift_id})
    return {"ok": True}


@router.post("/{guild_id}/ForceStartShift/{user_id}")
async def force_start_shift(context: Guild, user_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    existing = await shift_service.active_shift(context.guild_id, user_id)
    if existing:
        return JSONResponse({"message": "That member is already on duty."}, status_code=409)

    from app.services.panel_actions import start_shift

    shift_type = text(body.get("type"), "Default")
    stored = await settings_service.load(context.guild_id)
    if not await shift_service.may_use(context.guild_id, user_id, stored, shift_type):
        return JSONResponse(
            {"message": "This individual does not have access to this shift type."},
            status_code=403,
        )

    document = await start_shift(context.guild_id, user_id, shift_type)
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Force started a shift", f"/dashboard/{SECTION}", {"user_id": user_id},
    )
    return {"ok": True, "shift": {"ID": str(document["_id"])}}


@router.post("/{guild_id}/ForceEndShift/{shift_id}")
async def force_end_shift(context: Guild, shift_id: str = Path()):
    context.require(permissions.MANAGEMENT, "panel.shift.forceEnd")

    from app.services.panel_actions import end_shift

    ended = await end_shift(context.guild_id, shift_id)
    if not ended:
        return JSONResponse({"message": "That shift is not running."}, status_code=404)

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Force ended a shift", f"/dashboard/{SECTION}", {"id": shift_id},
    )
    return {"ok": True}


@router.delete("/{guild_id}/VoidShift/{shift_id}")
@router.post("/{guild_id}/VoidShift/{shift_id}")
async def void_shift(context: Guild, shift_id: str = Path()):
    context.require(permissions.MANAGEMENT, "panel.shift.void")

    document = await db.shifts_col().find_one(
        {"_id": shift_service.identifier(shift_id), "Guild": int(context.guild_id)}
    )
    if not document:
        return JSONResponse({"message": "That shift no longer exists."}, status_code=404)

    await db.shifts_col().delete_one({"_id": document["_id"]})
    await botipc.notify(
        "/duty_voided_actions",
        {"guild_id": int(context.guild_id), "user_id": int(document.get("UserID", 0)), "shift_id": shift_id},
    )

    broker.publish(context.guild_id, "voidShift", {"id": shift_id})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Voided a shift", f"/dashboard/{SECTION}", {"id": shift_id},
    )
    return {"ok": True}


@router.post("/{guild_id}/{user_id}/AdminToggleBreak")
async def admin_toggle_break(context: Guild, user_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    from app.services.panel_actions import toggle_break

    document = await shift_service.active_shift(context.guild_id, user_id)
    if not document:
        return JSONResponse({"message": "That member is not on duty."}, status_code=404)

    await toggle_break(context.guild_id, str(document["_id"]))
    return {"ok": True}


# --- shift snapshots --------------------------------------------------------


@router.post("/{guild_id}/SaveServerShifts")
async def save_shift_snapshot(context: Guild):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    documents = await shift_service.find(context.guild_id)
    code = new_id()[:8].upper()

    await db.snapshots_col().insert_one(
        {
            "_id": code,
            "code": code,
            "guild_id": context.guild_id,
            "created_at": now(),
            "created_by": context.discord_id,
            "shifts": documents,
        }
    )

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Saved a shift snapshot", f"/dashboard/{SECTION}", {"code": code, "shifts": len(documents)},
    )
    return {"code": code, "shifts": len(documents)}


@router.post("/{guild_id}/GetSavedShifts")
async def get_saved_shifts(context: Guild, body: dict = Body(default_factory=dict)) -> dict:
    context.require(permissions.MANAGEMENT, permissions.view_key(SECTION))

    document = await db.snapshots_col().find_one({"code": text(body.get("code"))})
    if not document or document.get("guild_id") != context.guild_id:
        return {"guild_id": "", "shifts": []}

    return {
        "guild_id": document.get("guild_id"),
        "shifts": await shift_service.decorate(context.guild_id, document.get("shifts") or []),
    }


@router.get("/{guild_id}/GetSavedShiftCodes")
async def saved_shift_codes(context: Guild) -> dict:
    context.require(permissions.MANAGEMENT, permissions.view_key(SECTION))

    cursor = db.snapshots_col().find({"guild_id": context.guild_id}, {"shifts": 0}).sort("created_at", -1)
    documents = await cursor.to_list(length=None)

    return {
        "codes": [
            {"code": text(entry.get("code")), "created_at": integer(entry.get("created_at"))}
            for entry in documents
        ]
    }


@router.delete("/{guild_id}/DeleteSavedShiftCode/{code}")
async def delete_snapshot(context: Guild, code: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    await db.snapshots_col().delete_one({"code": code, "guild_id": context.guild_id})
    return {"ok": True}


@router.post("/{guild_id}/RestoreShifts/{code}")
async def restore_snapshot(context: Guild, code: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    document = await db.snapshots_col().find_one({"code": code, "guild_id": context.guild_id})
    if not document:
        return JSONResponse({"message": "That snapshot no longer exists."}, status_code=404)

    shifts = document.get("shifts") or []
    await db.shifts_col().delete_many({"Guild": int(context.guild_id)})
    if shifts:
        await db.shifts_col().insert_many(shifts)

    broker.publish(context.guild_id, "startShift", {"restored": code})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Restored a shift snapshot", f"/dashboard/{SECTION}", {"code": code, "shifts": len(shifts)},
    )
    return {"ok": True, "shifts": len(shifts)}


# --- punishment presets -----------------------------------------------------


def _preset(document: dict) -> dict:
    return {
        "name": text(document.get("name")),
        "result": text(document.get("result")),
        "type": text(document.get("type")),
        "permissionLevel": integer(document.get("permissionLevel")),
    }


@router.get("/{guild_id}/GetServerPunishmentPresets")
async def get_presets(context: Guild) -> dict:
    cursor = db.presets_col().find({"guild_id": context.guild_id})
    documents = await cursor.to_list(length=None)
    return {"presets": [_preset(entry) for entry in documents]}


@router.post("/{guild_id}/SetServerPunishmentPreset")
async def create_preset(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.punishments.manage")

    name = text(body.get("name")).strip()[:100]
    if not name:
        return JSONResponse({"message": "A preset needs a name."}, status_code=400)

    existing = await db.presets_col().find_one({"guild_id": context.guild_id, "name": name})
    if existing:
        return JSONResponse({"message": f"You already have a preset called {name}."}, status_code=409)

    await db.presets_col().insert_one(
        {
            "_id": new_id(),
            "guild_id": context.guild_id,
            "name": name,
            "result": text(body.get("result")),
            "type": text(body.get("type")),
            "permissionLevel": integer(body.get("permissionLevel")),
        }
    )
    return {"ok": True}


@router.patch("/{guild_id}/EditServerPunishmentPreset")
async def edit_preset(context: Guild, oldName: str = Query(default=""), body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.punishments.manage")

    name = text(body.get("name")).strip()[:100]
    if name != oldName:
        clash = await db.presets_col().find_one({"guild_id": context.guild_id, "name": name})
        if clash:
            return JSONResponse({"message": f"You already have a preset called {name}."}, status_code=409)

    result = await db.presets_col().update_one(
        {"guild_id": context.guild_id, "name": oldName},
        {
            "$set": {
                "name": name,
                "result": text(body.get("result")),
                "type": text(body.get("type")),
                "permissionLevel": integer(body.get("permissionLevel")),
            }
        },
    )
    if not result.matched_count:
        return JSONResponse({"message": "That preset no longer exists."}, status_code=404)
    return {"ok": True}


@router.delete("/{guild_id}/DeleteServerPunishmentPreset")
async def delete_preset(context: Guild, name: str = Query(default="")):
    context.require(permissions.MANAGEMENT, "dashboard.punishments.manage")

    await db.presets_col().delete_one({"guild_id": context.guild_id, "name": name})
    return {"ok": True}


# --- member search ----------------------------------------------------------


@router.get("/{guild_id}/SearchMembers")
async def search_members(context: Guild, query: str = Query(default="")) -> dict:
    if not query.strip():
        return {"members": []}

    members = await discord.search_members(context.guild_id, query.strip())

    return {
        "members": [
            {
                "nick": member.get("nick") or "",
                "user": {
                    "id": str((member.get("user") or {}).get("id", "")),
                    "username": (member.get("user") or {}).get("username", ""),
                    "global_name": (member.get("user") or {}).get("global_name") or "",
                    "avatar": discord.avatar_url(
                        str((member.get("user") or {}).get("id", "")),
                        (member.get("user") or {}).get("avatar"),
                    ),
                },
            }
            for member in members
        ]
    }


@router.post("/{guild_id}/CompareMembers")
async def compare_members(context: Guild, body: list[str] = Body(default_factory=list)) -> dict:
    """Match in-game usernames against guild nicknames for the Discord check."""
    members = await discord.list_members(context.guild_id)

    wanted = [entry.lower() for entry in body if isinstance(entry, str)]
    matched = []

    for member in members:
        user = member.get("user") or {}
        nick = (member.get("nick") or "").lower()
        username = (user.get("username") or "").lower()

        if not any(name and (name in nick or name == username) for name in wanted):
            continue

        matched.append(
            {
                "Nick": member.get("nick") or user.get("global_name") or user.get("username") or "",
                "Snowflake": str(user.get("id", "")),
                "ID": str(user.get("id", "")),
                "Name": user.get("global_name") or user.get("username") or "",
            }
        )

    return {"Members": matched}
