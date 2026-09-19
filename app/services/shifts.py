"""Shared helpers for reading the bot's `shift_management` documents."""

from typing import Any

from bson import ObjectId
from bson.errors import InvalidId

from app.core import db
from app.core.util import integer, num, text


def elapsed(document: dict) -> int:
    """Seconds actually worked: wall clock, minus breaks, plus manual changes."""
    start = integer(document.get("StartEpoch"))
    end = integer(document.get("EndEpoch"))
    if not start:
        return 0

    from app.core.util import now as _now

    finish = end or _now()

    paused = 0
    for entry in document.get("Breaks") or []:
        break_start = integer(entry.get("StartEpoch"))
        break_end = integer(entry.get("EndEpoch")) or finish
        if break_end > break_start:
            paused += break_end - break_start

    total = finish - start - paused + integer(document.get("AddedTime")) - integer(document.get("RemovedTime"))
    return max(0, total)


def on_break(document: dict) -> bool:
    return any(integer(entry.get("EndEpoch")) == 0 for entry in document.get("Breaks") or [])


def serialise(document: dict, username: str = "", nickname: str = "") -> dict:
    """Shape one shift the way the frontend's `readShift` expects."""
    return {
        "ID": str(document.get("_id", "")),
        "UserID": str(document.get("UserID", "")),
        "Username": username or text(document.get("Username")),
        "Nickname": nickname or text(document.get("Nickname")),
        "Type": text(document.get("Type"), "Default"),
        "Guild": str(document.get("Guild", "")),
        "StartEpoch": integer(document.get("StartEpoch")),
        "EndEpoch": integer(document.get("EndEpoch")),
        "AddedTime": integer(document.get("AddedTime")),
        "RemovedTime": integer(document.get("RemovedTime")),
        "Breaks": [
            {
                "StartEpoch": integer(entry.get("StartEpoch")),
                "EndEpoch": integer(entry.get("EndEpoch")),
            }
            for entry in document.get("Breaks") or []
        ],
        "Moderations": document.get("Moderations") or [],
    }


async def decorate(guild_id: str, documents: list[dict]) -> list[dict]:
    """Attach Discord usernames and nicknames to a batch of shifts."""
    from app.services import discord

    user_ids = {str(entry.get("UserID")) for entry in documents if entry.get("UserID")}
    names: dict[str, tuple[str, str]] = {}

    for user_id in user_ids:
        member = await discord.get_member(guild_id, user_id)
        if member:
            user = member.get("user") or {}
            names[user_id] = (
                user.get("global_name") or user.get("username") or "",
                member.get("nick") or "",
            )
        else:
            profile = await discord.get_user(user_id)
            names[user_id] = ((profile or {}).get("username", ""), "")

    result = []
    for document in documents:
        username, nickname = names.get(str(document.get("UserID")), ("", ""))
        result.append(serialise(document, username, nickname))
    return result


def identifier(shift_id: Any) -> Any:
    """A matcher for a shift's `_id`, whatever type it was stored as.

    Shifts opened from the panel are given a string id, while the bot's own
    shifts get an ObjectId, so querying by one form silently misses the other
    and the shift looks as though it no longer exists.
    """
    raw = str(shift_id or "")
    if not raw:
        return raw

    try:
        return {"$in": [raw, ObjectId(raw)]}
    except (InvalidId, TypeError):
        return raw


async def active_shift(guild_id: str, user_id: str) -> dict | None:
    if not db.available():
        return None
    return await db.shifts_col().find_one(
        {"Guild": int(guild_id), "UserID": int(user_id), "EndEpoch": 0}
    )


async def find(guild_id: str, **query: Any) -> list[dict]:
    if not db.available():
        return []
    cursor = db.shifts_col().find({"Guild": int(guild_id), **query})
    return await cursor.to_list(length=None)
