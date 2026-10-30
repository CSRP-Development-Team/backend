"""Shift waves: fixed periods of shift time that close and archive themselves.

A wave owns every shift logged between its start and its end. When the end
passes, `close` freezes the wave: anyone still on duty is ended at the cutoff so
their time lands in the wave they worked it in, a fresh shift is opened for them
in the new wave, and the live `shift_management` collection is emptied of
everything the wave took. The archived copy is what the dashboard reads back, so
rankings never change after the fact.

Closing is claimed with a single atomic update, so two workers racing the same
deadline cannot archive the same wave twice.
"""

import logging
from typing import Any

from app.core import db
from app.core.util import integer, new_id, now, text
from app.services import (
    botipc,
    discord,
    inactivity,
    quota as quota_service,
    settings as settings_service,
    shifts as shift_service,
)

logger = logging.getLogger(__name__)

DEFAULT_LENGTH = 1_209_600
MINIMUM_LENGTH = 3_600


def _length(value: Any) -> int:
    seconds = integer(value)
    return seconds if seconds >= MINIMUM_LENGTH else DEFAULT_LENGTH


def summary(document: dict) -> dict:
    """A wave without its archived shifts, for list views."""
    return {
        "id": str(document.get("_id", "")),
        "number": integer(document.get("number")),
        "status": text(document.get("status"), "closed"),
        "start_at": integer(document.get("start_at")),
        "end_at": integer(document.get("end_at")),
        "length": integer(document.get("length")),
        "closed_at": integer(document.get("closed_at")),
        "created_by": str(document.get("created_by", "")),
        "created_by_username": text(document.get("created_by_username")),
        "closed_by_username": text(document.get("closed_by_username")),
        "total_seconds": integer(document.get("total_seconds")),
        "total_shifts": integer(document.get("total_shifts")),
        "staff_count": integer(document.get("staff_count")),
    }


def detail(document: dict) -> dict:
    """A closed wave with its rankings attached."""
    return {
        **summary(document),
        "rankings": document.get("rankings") or [],
    }


async def current(guild_id: str) -> dict | None:
    if not db.available():
        return None
    return await db.shift_waves_col().find_one({"guild_id": str(guild_id), "status": "open"})


async def history(guild_id: str) -> list[dict]:
    if not db.available():
        return []

    cursor = (
        db.shift_waves_col()
        .find({"guild_id": str(guild_id), "status": "closed"}, {"shifts": 0, "rankings": 0})
        .sort("start_at", -1)
    )
    return await cursor.to_list(length=None)


async def _next_number(guild_id: str) -> int:
    if not db.available():
        return 1

    cursor = db.shift_waves_col().find({"guild_id": str(guild_id)}, {"number": 1}).sort("number", -1).limit(1)
    latest = await cursor.to_list(length=1)
    return integer(latest[0].get("number")) + 1 if latest else 1


async def _create(
    guild_id: str,
    start_at: int,
    end_at: int,
    length: int,
    created_by: str = "",
    created_by_username: str = "",
) -> dict:
    document = {
        "_id": new_id(),
        "guild_id": str(guild_id),
        "number": await _next_number(guild_id),
        "status": "open",
        "start_at": start_at,
        "end_at": end_at,
        "length": length,
        "created_at": now(),
        "created_by": str(created_by),
        "created_by_username": created_by_username,
    }

    await db.shift_waves_col().insert_one(document)
    return document


async def schedule(
    guild_id: str,
    end_at: int,
    length: int,
    created_by: str = "",
    created_by_username: str = "",
) -> dict:
    """Open the guild's wave, or move the end of the one already running."""
    window = _length(length)
    open_wave = await current(guild_id)

    if open_wave:
        await db.shift_waves_col().update_one(
            {"_id": open_wave["_id"]},
            {"$set": {"end_at": end_at, "length": window}},
        )
        return {**open_wave, "end_at": end_at, "length": window}

    return await _create(guild_id, now(), end_at, window, created_by, created_by_username)


async def _quotas(guild_id: str) -> dict:
    stored = await settings_service.load(guild_id)
    return stored.get("shift_management") or {}


async def rank(guild_id: str, documents: list[dict]) -> list[dict]:
    """Per member totals for a set of shifts, best first."""
    shift_settings = await _quotas(guild_id)

    tally: dict[str, dict] = {}
    for document in documents:
        user_id = str(document.get("UserID", ""))
        if not user_id:
            continue

        entry = tally.setdefault(
            user_id,
            {"user_id": user_id, "seconds": 0, "shifts": 0, "moderations": 0},
        )
        entry["seconds"] += shift_service.elapsed(document)
        entry["shifts"] += 1
        entry["moderations"] += len(document.get("Moderations") or [])

    if not tally:
        return []

    roles: dict[str, set[str]] = {}
    names: dict[str, tuple[str, str]] = {}
    pictures: dict[str, tuple[str, str]] = {}

    # The bot answers from its own member cache in a fraction of a second. The
    # Discord API walk is the fallback for when it cannot, and is tens of
    # seconds on a large server.
    from app.services import botipc

    profiles = await botipc.member_profiles(guild_id, user_ids=sorted(tally))
    if profiles is not None:
        for user_id, member in profiles.items():
            roles[user_id] = {str(entry) for entry in member.get("roles") or []}
            names[user_id] = (
                member.get("global_name") or member.get("username") or "",
                member.get("nick") or "",
            )
            pictures[user_id] = (member.get("username") or "", member.get("avatar_url") or "")
    else:
        for member in await discord.list_members(guild_id):
            user = member.get("user") or {}
            user_id = str(user.get("id", ""))
            if not user_id:
                continue

            roles[user_id] = {str(entry) for entry in member.get("roles") or []}
            names[user_id] = (
                user.get("global_name") or user.get("username") or "",
                member.get("nick") or "",
            )

    ranked = []
    for user_id, entry in tally.items():
        quota = quota_service.resolve(shift_settings, roles.get(user_id, set()))

        username, nickname = names.get(user_id, ("", ""))
        handle, avatar_url = pictures.get(user_id, ("", ""))
        shifts_logged = entry["shifts"]

        ranked.append(
            {
                **entry,
                "username": username or "Unknown member",
                "nickname": nickname,
                "handle": handle,
                "avatar_url": avatar_url,
                "average": entry["seconds"] // shifts_logged if shifts_logged else 0,
                "quota": quota,
                "met_quota": entry["seconds"] >= quota,
            }
        )

    ranked.sort(key=lambda entry: entry["seconds"], reverse=True)
    for position, entry in enumerate(ranked, start=1):
        entry["rank"] = position

    return ranked


def shift_type(document: dict) -> str:
    return text(document.get("Type")).strip() or "Default"


async def rank_by_type(guild_id: str, documents: list[dict]) -> dict[str, list[dict]]:
    """Rankings for each shift type, when the shifts cover more than one."""
    grouped: dict[str, list[dict]] = {}
    for document in documents:
        grouped.setdefault(shift_type(document), []).append(document)
    if len(grouped) < 2:
        return {}
    return {name: await rank(guild_id, grouped[name]) for name in sorted(grouped, key=str.lower)}


def _freeze(document: dict, cutoff: int) -> dict:
    """Close an in progress shift at the cutoff so its time counts here."""
    frozen = dict(document)

    if not integer(frozen.get("EndEpoch")):
        frozen["EndEpoch"] = max(cutoff, integer(frozen.get("StartEpoch")))

    frozen["Breaks"] = [
        {**entry, "EndEpoch": integer(entry.get("EndEpoch")) or cutoff}
        for entry in frozen.get("Breaks") or []
    ]
    return frozen


def _restart(document: dict, cutoff: int) -> dict:
    """The replacement shift for somebody who was on duty at the cutoff."""
    on_break = any(not integer(entry.get("EndEpoch")) for entry in document.get("Breaks") or [])

    return {
        "UserID": document.get("UserID"),
        "Username": document.get("Username"),
        "Nickname": document.get("Nickname"),
        "Type": document.get("Type") or "Default",
        "Guild": document.get("Guild"),
        "StartEpoch": cutoff,
        "EndEpoch": 0,
        "AddedTime": 0,
        "RemovedTime": 0,
        "Breaks": [{"StartEpoch": cutoff, "EndEpoch": 0}] if on_break else [],
        "Moderations": [],
    }


async def close(
    wave: dict,
    closed_by: str = "",
    closed_by_username: str = "",
    cutoff: int = 0,
) -> dict | None:
    """Archive a wave, clear its shifts and open the next one.

    `cutoff` overrides the wave's own end, which is what closing early uses so
    the archived period matches when it actually stopped. Returns the closed
    wave, or None if another worker claimed it first.
    """
    if not db.available():
        return None

    claimed = await db.shift_waves_col().find_one_and_update(
        {"_id": wave["_id"], "status": "open"},
        {"$set": {"status": "closing"}},
    )
    if not claimed:
        return None

    cutoff = cutoff or integer(claimed.get("end_at")) or now()
    guild_id = str(claimed.get("guild_id"))

    live = await shift_service.find(guild_id)
    archived = [_freeze(document, cutoff) for document in live]
    resume = [_restart(document, cutoff) for document in live if not integer(document.get("EndEpoch"))]

    rankings = await rank(guild_id, archived)
    total_seconds = sum(entry["seconds"] for entry in rankings)

    await db.shift_waves_col().update_one(
        {"_id": claimed["_id"]},
        {
            "$set": {
                "status": "closed",
                "end_at": cutoff,
                "closed_at": now(),
                "closed_by": str(closed_by),
                "closed_by_username": closed_by_username,
                "shifts": archived,
                "rankings": rankings,
                "total_seconds": total_seconds,
                "total_shifts": len(archived),
                "staff_count": len(rankings),
            }
        },
    )

    identifiers = [document["_id"] for document in live if document.get("_id") is not None]
    if identifiers:
        await db.shifts_col().delete_many({"_id": {"$in": identifiers}})
    if resume:
        await db.shifts_col().insert_many(resume)

    stored = await settings_service.load(guild_id)
    configured = (stored.get("shift_waves") or {}).get("length")
    length = _length(configured or claimed.get("length"))
    following = await _create(guild_id, cutoff, cutoff + length, length)

    closed = await db.shift_waves_col().find_one({"_id": claimed["_id"]}) or {}
    logger.info(
        "closed shift wave %s for guild %s: %s shifts, %s staff, %s resumed",
        claimed["_id"],
        guild_id,
        len(archived),
        len(rankings),
        len(resume),
    )

    await _announce(guild_id, closed, following)

    try:
        await inactivity.award(guild_id, closed)
    except Exception:
        # The wave is already archived; a failed notice must not undo that.
        logger.exception("raising inactivity points for wave %s failed", claimed["_id"])

    return closed


async def _announce(guild_id: str, closed: dict, following: dict) -> None:
    """Hand the closed wave to the bot so it can post and DM. Best effort."""
    stored = await settings_service.load(guild_id)
    wave_settings = stored.get("shift_waves") or {}

    if not wave_settings.get("announce") and not wave_settings.get("direct_message"):
        return

    rankings = closed.get("rankings") or []

    await botipc.notify(
        "/shift_wave_closed",
        {
            "guild_id": int(guild_id),
            "wave": {
                "id": str(closed.get("_id", "")),
                "number": integer(closed.get("number")),
                "start_at": integer(closed.get("start_at")),
                "end_at": integer(closed.get("end_at")),
                "total_seconds": integer(closed.get("total_seconds")),
                "total_shifts": integer(closed.get("total_shifts")),
                "staff_count": integer(closed.get("staff_count")),
            },
            "next_end_at": integer(following.get("end_at")),
            "channel": wave_settings.get("channel"),
            "announce": wave_settings.get("announce") is True,
            "direct_message": wave_settings.get("direct_message") is True,
            "rankings": [
                {
                    "user_id": int(entry["user_id"]),
                    "username": entry["username"],
                    "rank": entry["rank"],
                    "seconds": entry["seconds"],
                    "shifts": entry["shifts"],
                    "moderations": entry["moderations"],
                    "quota": entry["quota"],
                    "met_quota": entry["met_quota"],
                }
                for entry in rankings
                if str(entry.get("user_id", "")).isdigit()
            ],
        },
    )


async def close_due() -> int:
    """Close every wave whose end has passed. Driven by the scheduler."""
    if not db.available():
        return 0

    cursor = db.shift_waves_col().find({"status": "open", "end_at": {"$lte": now()}})
    due = await cursor.to_list(length=None)

    closed = 0
    for wave in due:
        stored = await settings_service.load(str(wave.get("guild_id")))
        if not (stored.get("shift_waves") or {}).get("enabled"):
            continue

        try:
            if await close(wave):
                closed += 1
        except Exception:
            logger.exception("closing shift wave %s failed", wave.get("_id"))
            await db.shift_waves_col().update_one({"_id": wave["_id"]}, {"$set": {"status": "open"}})

    return closed
