"""Department shifts: members going on duty, their callsigns, and weekly totals.

A department's shift settings live on its document under `shifts`. Shifts are
kept one document each in `panel_department_shifts`, with manual time changes
stored as adjustments, which are shifts that start and end at once and carry a
signed number of seconds. Totals are counted per week, the week starting on the
day and hour the department picks in its own time zone.

The on duty roles and the shift log are the bot's to apply, since they need a
gateway connection, so every change is pushed to it and never waited on.
"""

import logging
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.core import db
from app.core.util import integer, new_id, now, text
from app.services import botipc, department_deployments, discord

logger = logging.getLogger(__name__)

MAX_TYPES = 15
MAX_CALLSIGN = 16
MAX_QUOTA = 7 * 24 * 3600
MAX_ADJUSTMENT = 7 * 24 * 3600

_CALLSIGN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 \-]*$")


class ShiftError(ValueError):
    pass


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def _ids(value: Any) -> list[str]:
    return [str(entry) for entry in value or [] if str(entry).isdigit()]


# --- settings ----------------------------------------------------------------


def settings(document: dict) -> dict:
    raw = document.get("shifts") if isinstance(document.get("shifts"), dict) else {}
    zone = text(raw.get("time_zone")) or "UTC"
    return {
        "log_channel": text(raw.get("log_channel")),
        "on_duty_role": text(raw.get("on_duty_role")),
        "types": [
            {
                "id": text(entry.get("id")),
                "name": text(entry.get("name")),
                "role_id": text(entry.get("role_id")),
                "allowed_role_ids": _ids(entry.get("allowed_role_ids")),
            }
            for entry in raw.get("types") or []
            if isinstance(entry, dict) and text(entry.get("id"))
        ],
        "week_day": min(6, max(0, integer(raw.get("week_day")))),
        "week_hour": min(23, max(0, integer(raw.get("week_hour")))),
        "time_zone": _zone(zone).key,
        "quota": min(MAX_QUOTA, max(0, integer(raw.get("quota")))),
    }


def clean_settings(value: Any, role_ids: set[str], channel_ids: set[str]) -> dict:
    """Validated shift settings, or raises ValueError."""
    raw = value if isinstance(value, dict) else {}

    zone = text(raw.get("time_zone")) or "UTC"
    try:
        ZoneInfo(zone)
    except Exception:
        raise ValueError("Pick a valid time zone for the shift week.")

    channel = text(raw.get("log_channel"))
    if channel and channel not in channel_ids:
        raise ValueError("The shift log channel is not in the department server.")

    on_duty = text(raw.get("on_duty_role"))
    if on_duty and on_duty not in role_ids:
        raise ValueError("The on duty role is not in the department server.")

    types = []
    for entry in raw.get("types") or []:
        if not isinstance(entry, dict):
            continue
        name = text(entry.get("name")).strip()[:50]
        if not name:
            raise ValueError("Every shift type needs a name.")
        role = text(entry.get("role_id"))
        if role and role not in role_ids:
            raise ValueError(f"The role for {name} is not in the department server.")
        types.append(
            {
                "id": text(entry.get("id")) or new_id(),
                "name": name,
                "role_id": role,
                "allowed_role_ids": [entry for entry in _ids(entry.get("allowed_role_ids")) if entry in role_ids],
            }
        )
        if len(types) > MAX_TYPES:
            raise ValueError(f"A department can have up to {MAX_TYPES} shift types.")

    return {
        "log_channel": channel,
        "on_duty_role": on_duty,
        "types": types,
        "week_day": min(6, max(0, integer(raw.get("week_day")))),
        "week_hour": min(23, max(0, integer(raw.get("week_hour")))),
        "time_zone": zone,
        "quota": min(MAX_QUOTA, max(0, integer(raw.get("quota")))),
    }


def quotas(document: dict, roles: set[str]) -> dict:
    """What a member owes this week: seconds on duty, deployments hosted and attended.

    Their highest rank's own quota wins where it sets one, and the department's
    applies otherwise. A rank set to 0 is exempt.
    """
    found = {
        "quota": settings(document)["quota"],
        "host_quota": department_deployments.settings(document)["host_quota"],
        "attend_quota": department_deployments.settings(document)["attend_quota"],
    }
    rank = next(
        (
            entry
            for entry in document.get("ranks") or []
            if isinstance(entry, dict) and text(entry.get("role_id")) in roles
        ),
        None,
    )
    for key in found:
        if rank and rank.get(key) is not None:
            found[key] = max(0, integer(rank.get(key)))
    return found


# --- time --------------------------------------------------------------------


def week(config: dict, offset: int = 0, at: int | None = None) -> tuple[int, int]:
    """The start and end of a shift week, `offset` weeks before the current one."""
    zone = _zone(config["time_zone"])
    local = datetime.fromtimestamp(at or now(), zone)
    start = local.replace(hour=config["week_hour"], minute=0, second=0, microsecond=0)
    start -= timedelta(days=(local.weekday() - config["week_day"]) % 7)
    if start > local:
        start -= timedelta(days=7)
    start -= timedelta(days=7 * max(0, offset))
    end = start + timedelta(days=7)
    return int(start.timestamp()), int(end.timestamp())


def break_seconds(shift: dict, at: int | None = None) -> int:
    moment = at or now()
    total = 0
    for entry in shift.get("breaks") or []:
        begin = integer(entry.get("start"))
        finish = integer(entry.get("end")) or moment
        total += max(0, finish - begin)
    return total


def on_break(shift: dict) -> bool:
    breaks = shift.get("breaks") or []
    return bool(breaks) and not integer(breaks[-1].get("end"))


def seconds(shift: dict, at: int | None = None) -> int:
    if shift.get("adjustment") or integer(shift.get("ended_at")):
        return integer(shift.get("seconds"))
    moment = at or now()
    return max(0, moment - integer(shift.get("started_at")) - break_seconds(shift, moment))


def serialise(shift: dict) -> dict:
    return {
        "id": str(shift.get("_id", "")),
        "user_id": text(shift.get("user_id")),
        "type_id": text(shift.get("type_id")),
        "type_name": text(shift.get("type_name")),
        "callsign": text(shift.get("callsign")),
        "started_at": integer(shift.get("started_at")),
        "ended_at": integer(shift.get("ended_at")),
        "on_break": on_break(shift),
        "break_seconds": break_seconds(shift),
        "seconds": seconds(shift),
        "adjustment": bool(shift.get("adjustment")),
        "voided": bool(shift.get("voided")),
        "added_by": text(shift.get("added_by")),
    }


# --- callsigns ---------------------------------------------------------------


def _member_key(department_id: str, user_id: str) -> str:
    return f"{department_id}:{user_id}"


async def members(department_id: str) -> dict[str, dict]:
    if not db.available():
        return {}
    found = {}
    async for entry in db.department_members_col().find({"department_id": str(department_id)}):
        found[text(entry.get("user_id"))] = entry
    return found


async def callsign_of(department_id: str, user_id: str) -> str:
    entry = await db.department_members_col().find_one({"_id": _member_key(department_id, user_id)})
    return text((entry or {}).get("callsign"))


def clean_callsign(value: Any) -> str:
    callsign = text(value).strip().upper()[:MAX_CALLSIGN]
    if callsign and not _CALLSIGN.match(callsign):
        raise ValueError("Callsigns can only use letters, numbers, spaces and dashes.")
    return callsign


async def set_callsign(department_id: str, user_id: str, callsign: str, by: str) -> None:
    callsign = clean_callsign(callsign)
    if callsign:
        taken = await db.department_members_col().find_one(
            {
                "department_id": str(department_id),
                "callsign": callsign,
                "user_id": {"$ne": str(user_id)},
            }
        )
        if taken:
            raise ValueError(f"{callsign} is already somebody else's callsign.")

    await db.department_members_col().update_one(
        {"_id": _member_key(department_id, user_id)},
        {
            "$set": {
                "department_id": str(department_id),
                "user_id": str(user_id),
                "callsign": callsign,
                "requested": "",
                "requested_at": 0,
                "updated_at": now(),
                "updated_by": str(by),
            }
        },
        upsert=True,
    )


async def request_callsign(department_id: str, user_id: str, callsign: str) -> None:
    callsign = clean_callsign(callsign)
    if not callsign:
        raise ValueError("Type the callsign you want.")
    await db.department_members_col().update_one(
        {"_id": _member_key(department_id, user_id)},
        {
            "$set": {
                "department_id": str(department_id),
                "user_id": str(user_id),
                "requested": callsign,
                "requested_at": now(),
            },
            "$setOnInsert": {"callsign": ""},
        },
        upsert=True,
    )


async def deny_request(department_id: str, user_id: str) -> None:
    await db.department_members_col().update_one(
        {"_id": _member_key(department_id, user_id)},
        {"$set": {"requested": "", "requested_at": 0}},
    )


# --- roster ------------------------------------------------------------------


async def roster(document: dict, extra_ids: list[str] | None = None) -> dict[str, dict]:
    """Everybody holding a rank in the department server, plus `extra_ids`.

    Each comes with their profile, their highest rank and their callsign.
    """
    guild_id = text(document.get("guild_id"))
    ranks = [rank for rank in document.get("ranks") or [] if isinstance(rank, dict)]
    rank_roles = [text(rank.get("role_id")) for rank in ranks if text(rank.get("role_id"))]
    if not guild_id:
        return {}

    profiles = (
        await botipc.member_profiles(guild_id, role_ids=rank_roles, user_ids=extra_ids or [])
        if rank_roles or extra_ids
        else {}
    ) or {}
    stored = await members(text(document.get("_id")))

    found = {}
    for user_id in set(profiles) | set(extra_ids or []):
        profile = profiles.get(user_id) or {}
        held = set(profile.get("roles") or [])
        rank_index, rank = next(
            ((index, rank) for index, rank in enumerate(ranks) if text(rank.get("role_id")) in held),
            (len(ranks), None),
        )
        entry = stored.get(user_id) or {}
        found[user_id] = {
            "user_id": user_id,
            "username": text(profile.get("username")),
            "name": text(profile.get("nick")) or text(profile.get("global_name")) or text(profile.get("username")),
            "avatar_url": text(profile.get("avatar_url")) or discord.default_avatar(user_id),
            "roles": sorted(held),
            "in_server": bool(profile),
            "rank_id": text((rank or {}).get("id")),
            "rank_name": text((rank or {}).get("name")),
            "rank_index": rank_index,
            "callsign": text(entry.get("callsign")),
            "requested": text(entry.get("requested")),
            "requested_at": integer(entry.get("requested_at")),
        }
    return found


async def member_roles(document: dict, user_id: str) -> set[str]:
    member = await discord.get_member(text(document.get("guild_id")), user_id)
    return {str(role) for role in (member or {}).get("roles") or []}


def usable_types(config: dict, held: set[str]) -> list[dict]:
    return [
        entry
        for entry in config["types"]
        if not entry["allowed_role_ids"] or held & set(entry["allowed_role_ids"])
    ]


# --- shifts ------------------------------------------------------------------


async def active(department_id: str, user_id: str) -> dict | None:
    return await db.department_shifts_col().find_one(
        {
            "department_id": str(department_id),
            "user_id": str(user_id),
            "ended_at": 0,
            "adjustment": {"$ne": True},
        }
    )


async def all_active(department_id: str) -> list[dict]:
    cursor = db.department_shifts_col().find(
        {"department_id": str(department_id), "ended_at": 0, "adjustment": {"$ne": True}}
    ).sort("started_at", 1)
    return await cursor.to_list(length=None)


async def _push(document: dict, event: str, shift: dict, by: str) -> None:
    config = settings(document)
    type_role = next(
        (entry["role_id"] for entry in config["types"] if entry["id"] == text(shift.get("type_id"))),
        "",
    )
    roles = [role for role in (config["on_duty_role"], type_role) if role]
    await botipc.notify(
        "/department_shift",
        {
            "guild_id": text(document.get("guild_id")),
            "user_id": text(shift.get("user_id")),
            "by": str(by),
            "event": event,
            "add_roles": roles if event == "start" else [],
            "remove_roles": roles if event in ("end", "void") else [],
            "log_channel": config["log_channel"],
            "department": {
                "name": text(document.get("name")),
                "short_name": text(document.get("short_name")),
                "colour": text(document.get("colour")),
            },
            "shift": serialise(shift),
        },
    )


async def start(document: dict, user_id: str, type_id: str, by: str, forced: bool = False) -> dict:
    department_id = text(document.get("_id"))
    if not text(document.get("guild_id")):
        raise ShiftError("This department has no Discord server linked yet.")
    if await active(department_id, user_id):
        raise ShiftError("Already on duty.")

    config = settings(document)
    chosen = None
    if config["types"]:
        choices = config["types"] if forced else usable_types(config, await member_roles(document, user_id))
        chosen = next((entry for entry in choices if entry["id"] == type_id), None)
        if not chosen:
            raise ShiftError("Pick a shift type you are allowed to use.")

    shift = {
        "_id": new_id(),
        "department_id": department_id,
        "guild_id": text(document.get("guild_id")),
        "user_id": str(user_id),
        "type_id": (chosen or {}).get("id", ""),
        "type_name": (chosen or {}).get("name", ""),
        "callsign": await callsign_of(department_id, user_id),
        "started_at": now(),
        "ended_at": 0,
        "breaks": [],
        "seconds": 0,
        "adjustment": False,
        "voided": False,
        "added_by": str(by) if forced else "",
    }
    await db.department_shifts_col().insert_one(shift)
    await _push(document, "start", shift, by)
    return shift


async def toggle_break(document: dict, user_id: str, by: str) -> dict:
    shift = await active(text(document.get("_id")), user_id)
    if not shift:
        raise ShiftError("Not on duty.")

    breaks = list(shift.get("breaks") or [])
    moment = now()
    if on_break(shift):
        breaks[-1] = {**breaks[-1], "end": moment}
        event = "resume"
    else:
        breaks.append({"start": moment, "end": 0})
        event = "break"

    await db.department_shifts_col().update_one({"_id": shift["_id"]}, {"$set": {"breaks": breaks}})
    shift = {**shift, "breaks": breaks}
    await _push(document, event, shift, by)
    return shift


async def end(document: dict, user_id: str, by: str) -> dict:
    shift = await active(text(document.get("_id")), user_id)
    if not shift:
        raise ShiftError("Not on duty.")

    moment = now()
    breaks = list(shift.get("breaks") or [])
    if on_break(shift):
        breaks[-1] = {**breaks[-1], "end": moment}
    shift = {**shift, "breaks": breaks}
    total = seconds(shift, moment)
    shift = {**shift, "ended_at": moment, "seconds": total}

    await db.department_shifts_col().update_one(
        {"_id": shift["_id"]},
        {"$set": {"ended_at": moment, "seconds": total, "breaks": breaks, "ended_by": str(by)}},
    )
    await _push(document, "end", shift, by)
    return shift


async def adjust(document: dict, user_id: str, amount: int, by: str) -> dict:
    amount = int(amount)
    if not amount or abs(amount) > MAX_ADJUSTMENT:
        raise ShiftError("Add or remove between a minute and a week of time.")

    moment = now()
    shift = {
        "_id": new_id(),
        "department_id": text(document.get("_id")),
        "guild_id": text(document.get("guild_id")),
        "user_id": str(user_id),
        "type_id": "",
        "type_name": "",
        "callsign": await callsign_of(text(document.get("_id")), user_id),
        "started_at": moment,
        "ended_at": moment,
        "breaks": [],
        "seconds": amount,
        "adjustment": True,
        "voided": False,
        "added_by": str(by),
    }
    await db.department_shifts_col().insert_one(shift)
    await _push(document, "adjust", shift, by)
    return shift


async def void(document: dict, shift_id: str, by: str) -> dict:
    shift = await db.department_shifts_col().find_one(
        {"_id": str(shift_id), "department_id": text(document.get("_id"))}
    )
    if not shift:
        raise ShiftError("That shift no longer exists.")
    if shift.get("voided"):
        raise ShiftError("That shift is already voided.")

    moment = now()
    changes: dict = {"voided": True, "voided_by": str(by), "voided_at": moment}
    if not shift.get("adjustment") and not integer(shift.get("ended_at")):
        changes["ended_at"] = moment
        changes["seconds"] = seconds(shift, moment)
    await db.department_shifts_col().update_one({"_id": shift["_id"]}, {"$set": changes})

    shift = {**shift, **changes}
    await _push(document, "void", shift, by)
    return shift


async def history(department_id: str, user_id: str, begin: int, finish: int) -> list[dict]:
    cursor = db.department_shifts_col().find(
        {
            "department_id": str(department_id),
            "user_id": str(user_id),
            "started_at": {"$gte": begin, "$lt": finish},
        }
    ).sort("started_at", -1)
    return await cursor.to_list(length=500)


async def totals(department_id: str, begin: int, finish: int) -> dict[str, dict]:
    found: dict[str, dict] = {}
    moment = now()
    async for shift in db.department_shifts_col().find(
        {
            "department_id": str(department_id),
            "started_at": {"$gte": begin, "$lt": finish},
            "voided": {"$ne": True},
        }
    ):
        user_id = text(shift.get("user_id"))
        entry = found.setdefault(user_id, {"seconds": 0, "shifts": 0})
        entry["seconds"] += seconds(shift, moment)
        if not shift.get("adjustment"):
            entry["shifts"] += 1
    for entry in found.values():
        entry["seconds"] = max(0, entry["seconds"])
    return found
