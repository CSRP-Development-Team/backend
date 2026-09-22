"""Shift mutations shared by the panel and the staff management dashboard.

Every write mirrors what the bot's own shift commands do, then tells the bot so
it can apply roles, nickname prefixes and log embeds.
"""

import logging

from app.core import db
from app.core.events import broker
from app.core.util import integer, new_id, now
from app.services import discord, shifts as shift_service
from app.services import botipc
from app.services.shifts import active_shift

logger = logging.getLogger(__name__)


async def start_shift(guild_id: str, user_id: str, shift_type: str = "Default") -> dict:
    # The bot records who the shift belongs to by name as well as by id, and
    # reads those fields back. Leaving them out here produced shifts it could
    # not display.
    member = await discord.get_member(str(guild_id), str(user_id))
    user = (member or {}).get("user") or {}
    username = user.get("global_name") or user.get("username") or ""

    document = {
        "_id": new_id(),
        "UserID": int(user_id),
        "Username": username,
        "Nickname": (member or {}).get("nick") or username,
        "Guild": int(guild_id),
        "Type": shift_type or "Default",
        "StartEpoch": now(),
        "EndEpoch": 0,
        "Breaks": [],
        "Moderations": [],
        "AddedTime": 0,
        "RemovedTime": 0,
    }

    await db.shifts_col().insert_one(document)
    await botipc.notify(
        "/duty_on_actions",
        {"guild_id": int(guild_id), "user_id": int(user_id), "shift_id": document["_id"], "type": document["Type"]},
    )

    broker.publish(guild_id, "startShift", {"id": document["_id"], "user_id": str(user_id)})
    return document


async def end_shift(guild_id: str, shift_id: str) -> dict | None:
    document = await db.shifts_col().find_one(
        {"_id": shift_service.identifier(shift_id), "Guild": int(guild_id), "EndEpoch": 0}
    )
    if not document:
        return None

    finished = now()
    breaks = document.get("Breaks") or []
    for entry in breaks:
        if integer(entry.get("EndEpoch")) == 0:
            entry["EndEpoch"] = finished

    await db.shifts_col().update_one(
        {"_id": document["_id"]}, {"$set": {"EndEpoch": finished, "Breaks": breaks}}
    )
    await botipc.notify(
        "/duty_off_actions",
        {"guild_id": int(guild_id), "user_id": integer(document.get("UserID")), "shift_id": shift_id},
    )

    broker.publish(guild_id, "endShift", {"id": shift_id, "user_id": str(document.get("UserID"))})
    return {**document, "EndEpoch": finished, "Breaks": breaks}


async def toggle_break(guild_id: str, shift_id: str) -> str | None:
    document = await db.shifts_col().find_one(
        {"_id": shift_service.identifier(shift_id), "Guild": int(guild_id), "EndEpoch": 0}
    )
    if not document:
        return None

    breaks = document.get("Breaks") or []
    open_break = next((entry for entry in breaks if integer(entry.get("EndEpoch")) == 0), None)

    if open_break:
        open_break["EndEpoch"] = now()
        action = "/duty_end_break_actions"
        state = "resumed"
    else:
        breaks.append({"StartEpoch": now(), "EndEpoch": 0})
        action = "/duty_break_actions"
        state = "paused"

    await db.shifts_col().update_one({"_id": document["_id"]}, {"$set": {"Breaks": breaks}})
    await botipc.notify(
        action,
        {"guild_id": int(guild_id), "user_id": integer(document.get("UserID")), "shift_id": shift_id},
    )

    broker.publish(guild_id, "toggleBreak", {"id": shift_id, "state": state})
    return state
