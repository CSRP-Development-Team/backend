"""Department leaves of absence: a member asking for time off, and a manager answering.

A department's settings live on its document under `loas`. Each request is one
document in `panel_department_loas`, numbered per department. A member has at
most one request waiting or leave running at a time.

An accepted leave that starts later is held until its start, then the leave
role is given. The scheduler starts and ends leaves on time, so nobody has to
be watching. A member on leave during a week owes no quota for it.

The request message, its buttons, the roles and the DMs are the bot's, so every
change is sent to it. Posting a request waits for the bot, which hands back the
message it posted.
"""

import logging
from typing import Any

from pymongo import ReturnDocument

from app.core import db
from app.core.util import integer, new_id, now, text
from app.services import botipc

logger = logging.getLogger(__name__)

MAX_REASON = 1000
MAX_DAYS = 365
DEFAULT_DAYS = 30
MAX_START_DAYS = 60

OPEN = ("pending", "accepted")


class LoaError(ValueError):
    pass


# --- settings ----------------------------------------------------------------


def settings(document: dict) -> dict:
    raw = document.get("loas") if isinstance(document.get("loas"), dict) else {}
    return {
        "enabled": raw.get("enabled") is True,
        "channel": text(raw.get("channel")),
        "ping_role": text(raw.get("ping_role")),
        "role": text(raw.get("role")),
        "max_days": min(MAX_DAYS, max(1, integer(raw.get("max_days"), DEFAULT_DAYS))),
    }


def clean_settings(value: Any, role_ids: set[str], channel_ids: set[str]) -> dict:
    """Validated leave settings, or raises ValueError."""
    raw = value if isinstance(value, dict) else {}

    channel = text(raw.get("channel"))
    if channel and channel not in channel_ids:
        raise ValueError("The leave request channel is not in the department server.")
    for key in ("ping_role", "role"):
        role = text(raw.get(key))
        if role and role not in role_ids:
            raise ValueError("A leave role is not in the department server.")
    if raw.get("enabled") is True and not channel:
        raise ValueError("Pick a channel for leave requests before turning them on.")

    return {
        "enabled": raw.get("enabled") is True,
        "channel": channel,
        "ping_role": text(raw.get("ping_role")),
        "role": text(raw.get("role")),
        "max_days": min(MAX_DAYS, max(1, integer(raw.get("max_days"), DEFAULT_DAYS))),
    }


# --- leaves ------------------------------------------------------------------


def serialise(loa: dict) -> dict:
    return {
        "id": str(loa.get("_id", "")),
        "number": integer(loa.get("number")),
        "user_id": text(loa.get("user_id")),
        "reason": text(loa.get("reason")),
        "status": text(loa.get("status")),
        "requested_at": integer(loa.get("requested_at")),
        "starts_at": integer(loa.get("starts_at")),
        "ends_at": integer(loa.get("ends_at")),
        "started": bool(loa.get("started")),
        "decided_by": text(loa.get("decided_by")),
        "decided_at": integer(loa.get("decided_at")),
        "ended_by": text(loa.get("ended_by")),
        "ended_at": integer(loa.get("ended_at")),
        "channel_id": text(loa.get("channel_id")),
        "message_id": text(loa.get("message_id")),
    }


def _department(document: dict) -> dict:
    return {
        "id": text(document.get("_id")),
        "name": text(document.get("name")),
        "short_name": text(document.get("short_name")),
        "colour": text(document.get("colour")),
    }


async def _number(document: dict) -> int:
    updated = await db.departments_col().find_one_and_update(
        {"_id": document["_id"]},
        {"$inc": {"loa_counter": 1}},
        projection={"loa_counter": 1},
        return_document=ReturnDocument.AFTER,
    )
    return integer((updated or {}).get("loa_counter"), 1)


async def _send(
    document: dict,
    event: str,
    loa: dict,
    by: str,
    add: list[str] | None = None,
    remove: list[str] | None = None,
    wait: bool = False,
) -> dict:
    payload = {
        "guild_id": text(document.get("guild_id")),
        "by": str(by),
        "event": event,
        "settings": settings(document),
        "department": _department(document),
        "loa": serialise(loa),
        "add_roles": add or [],
        "remove_roles": remove or [],
    }
    if not wait:
        await botipc.notify("/department_loa", payload)
        return {}
    status, body = await botipc.post("/department_loa", payload)
    return body if status == 200 else {}


def _role(document: dict) -> list[str]:
    role = settings(document)["role"]
    return [role] if role else []


async def find(department_id: str, loa_id: str) -> dict | None:
    return await db.department_loas_col().find_one({"_id": str(loa_id), "department_id": str(department_id)})


async def current(department_id: str, user_id: str) -> dict | None:
    """The member's waiting request or running leave, if they have one."""
    return await db.department_loas_col().find_one(
        {"department_id": str(department_id), "user_id": str(user_id), "status": {"$in": list(OPEN)}},
        sort=[("requested_at", -1)],
    )


async def active(department_id: str) -> list[dict]:
    """Accepted leaves that have not ended, soonest back first."""
    cursor = db.department_loas_col().find({"department_id": str(department_id), "status": "accepted"})
    return await cursor.sort("ends_at", 1).to_list(length=200)


async def request(document: dict, user_id: str, seconds: int, reason: Any, starts_in: int = 0) -> dict:
    config = settings(document)
    department_id = text(document.get("_id"))
    if not text(document.get("guild_id")):
        raise LoaError("This department has no Discord server linked yet.")
    if not config["enabled"] or not config["channel"]:
        raise LoaError("Leave requests are not turned on in this department.")

    reason = text(reason).strip()[:MAX_REASON]
    if not reason:
        raise LoaError("Give a reason for your leave.")
    if seconds <= 0:
        raise LoaError("Give how long your leave is, like 7d or 2w.")
    if seconds > config["max_days"] * 86400:
        days = config["max_days"]
        raise LoaError(f"A leave can be at most {days} day{'' if days == 1 else 's'} long here.")
    if starts_in < 0 or starts_in > MAX_START_DAYS * 86400:
        raise LoaError(f"A leave has to start within {MAX_START_DAYS} days.")

    existing = await current(department_id, user_id)
    if existing:
        if existing.get("status") == "pending":
            raise LoaError("You already have a leave request waiting for an answer.")
        raise LoaError("You are already on leave, or have one coming up.")

    moment = now()
    starts_at = moment + max(0, starts_in)
    loa = {
        "_id": new_id(),
        "department_id": department_id,
        "guild_id": text(document.get("guild_id")),
        "number": await _number(document),
        "user_id": str(user_id),
        "reason": reason,
        "status": "pending",
        "requested_at": moment,
        "starts_at": starts_at,
        "ends_at": starts_at + seconds,
        "started": False,
        "decided_by": "",
        "decided_at": 0,
        "ended_by": "",
        "ended_at": 0,
        "channel_id": "",
        "message_id": "",
    }
    await db.department_loas_col().insert_one(loa)

    posted = await _send(document, "request", loa, user_id, wait=True)
    channel_id, message_id = text(posted.get("channel_id")), text(posted.get("message_id"))
    if not (channel_id.isdigit() and message_id.isdigit()):
        await db.department_loas_col().delete_one({"_id": loa["_id"]})
        raise LoaError("Your request could not be posted. Ask a manager to check the leave request channel.")

    loa = {**loa, "channel_id": channel_id, "message_id": message_id}
    await db.department_loas_col().update_one(
        {"_id": loa["_id"]}, {"$set": {"channel_id": channel_id, "message_id": message_id}}
    )
    return loa


async def decide(document: dict, loa_id: str, by: str, accept: bool) -> dict:
    loa = await find(text(document.get("_id")), loa_id)
    if not loa:
        raise LoaError("That leave request no longer exists.")
    if text(loa.get("user_id")) == str(by):
        raise LoaError("You cannot answer your own leave request.")
    if loa.get("status") != "pending":
        raise LoaError("That leave request has already been answered.")

    moment = now()
    starting = accept and integer(loa.get("starts_at")) <= moment
    changes = {
        "status": "accepted" if accept else "denied",
        "decided_by": str(by),
        "decided_at": moment,
        "started": starting,
    }
    if accept and integer(loa.get("ends_at")) <= moment:
        raise LoaError("That leave would already be over.")

    updated = await db.department_loas_col().find_one_and_update(
        {"_id": loa["_id"], "status": "pending"}, {"$set": changes}, return_document=ReturnDocument.AFTER
    )
    if not updated:
        raise LoaError("That leave request has already been answered.")
    await _send(document, "accept" if accept else "deny", updated, by, add=_role(document) if starting else [])
    return updated


async def finish(document: dict, loa: dict, by: str, status: str) -> dict | None:
    """Ends a leave or withdraws a request. Returns None if it had already closed."""
    moment = now()
    updated = await db.department_loas_col().find_one_and_update(
        {"_id": loa["_id"], "status": {"$in": list(OPEN)}},
        {"$set": {"status": status, "ended_by": str(by), "ended_at": moment}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        return None
    remove = _role(document) if loa.get("status") == "accepted" and loa.get("started") else []
    await _send(document, status, updated, by, remove=remove)
    return updated


async def end(document: dict, user_id: str, by: str) -> dict:
    """Ends somebody's leave early, or withdraws their waiting request."""
    loa = await current(text(document.get("_id")), user_id)
    if not loa:
        raise LoaError("They have no leave running or waiting.")
    status = "cancelled" if loa.get("status") == "pending" else "ended"
    updated = await finish(document, loa, by, status)
    if not updated:
        raise LoaError("That leave has already ended.")
    return updated


async def sweep() -> int:
    """Starts accepted leaves whose time has come and ends the ones that are over."""
    moment = now()
    handled = 0
    departments: dict[str, dict | None] = {}

    async def department_of(loa: dict) -> dict | None:
        key = text(loa.get("department_id"))
        if key not in departments:
            departments[key] = await db.departments_col().find_one({"_id": key})
        return departments[key]

    due = db.department_loas_col().find({"status": "accepted", "ends_at": {"$lte": moment}})
    async for loa in due:
        document = await department_of(loa)
        if document and await finish(document, loa, "", "expired"):
            handled += 1

    starting = db.department_loas_col().find(
        {"status": "accepted", "started": False, "starts_at": {"$lte": moment}, "ends_at": {"$gt": moment}}
    )
    async for loa in starting:
        claimed = await db.department_loas_col().find_one_and_update(
            {"_id": loa["_id"], "status": "accepted", "started": False},
            {"$set": {"started": True}},
            return_document=ReturnDocument.AFTER,
        )
        document = await department_of(loa)
        if claimed and document:
            await _send(document, "start", claimed, "", add=_role(document))
            handled += 1

    return handled


async def on_leave(department_id: str, begin: int, finish_at: int) -> set[str]:
    """Members whose accepted leave covered any of the period."""
    found = set()
    async for loa in db.department_loas_col().find(
        {
            "department_id": str(department_id),
            "status": {"$in": ["accepted", "ended", "expired"]},
            "starts_at": {"$lt": finish_at},
            "ends_at": {"$gt": begin},
        },
        {"user_id": 1, "status": 1, "ended_at": 1, "starts_at": 1},
    ):
        if loa.get("status") == "ended" and integer(loa.get("ended_at")) <= max(begin, integer(loa.get("starts_at"))):
            continue
        found.add(text(loa.get("user_id")))
    return found
