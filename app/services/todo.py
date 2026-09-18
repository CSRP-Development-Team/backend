"""The panel's To Do queue.

Three things end up in one list: staff calls waiting on an answer, priorities
waiting on approval, and items this backend raises itself (a kicked player
coming straight back, an RDM burst). Only the last kind lives in `panel_todo`;
the other two are read in place so the panel and Discord never disagree about
whether something is still open.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from app.core import db
from app.core.events import broker
from app.core.util import integer, new_id, now, text
from app.services import botipc, prc

logger = logging.getLogger(__name__)

OPEN = "open"
COMPLETED = "completed"
DISMISSED = "dismissed"
EXPIRED = "expired"

RESOLVED = (COMPLETED, DISMISSED, EXPIRED)

# How long a raised item stays in the collection before Mongo drops it.
RETENTION_HOURS = 24

# How far back the completed section reaches.
DONE_WINDOW = 3600
DONE_LIMIT = 25
OPEN_LIMIT = 50

REQUEST_WINDOW = 3600


def _expiry(hours: int = RETENTION_HOURS) -> datetime:
    """A real datetime, because a Mongo TTL index ignores anything else."""
    return datetime.now(timezone.utc) + timedelta(hours=hours)


def serialise(document: dict) -> dict:
    resolution = document.get("resolution") or {}

    return {
        "id": text(document.get("_id")),
        "source": "todo",
        "kind": text(document.get("kind"), "todo"),
        "subject": {
            "id": text((document.get("subject") or {}).get("roblox_id")),
            "name": text((document.get("subject") or {}).get("name"), "Unknown"),
            "avatar": text((document.get("subject") or {}).get("avatar")),
        },
        "detail": text(document.get("detail")),
        "payload": document.get("payload") or {},
        "created_at": integer(document.get("created_at")),
        "deadline_at": integer(document.get("deadline_at")),
        "default_action": text(document.get("default_action"), "dismiss"),
        "actions": [text(entry) for entry in document.get("actions") or []],
        "status": text(document.get("status"), OPEN),
        "resolution": {
            "action": text(resolution.get("action")),
            "by_id": text(resolution.get("by_id")),
            "by_username": text(resolution.get("by_username")),
            "at": integer(resolution.get("at")),
        }
        if resolution
        else None,
    }


async def raise_item(
    guild_id: str,
    kind: str,
    *,
    subject: dict,
    detail: str = "",
    payload: dict | None = None,
    actions: list[str] | None = None,
    dedupe: str = "",
    deadline_seconds: int = 0,
    default_action: str = "dismiss",
) -> dict | None:
    """Add an item unless an open one with the same `dedupe` already exists.

    Returns the new document, or None when it was a duplicate, so callers can
    decide whether to publish a stream frame.
    """
    if not db.available():
        return None

    key = dedupe or new_id()

    existing = await db.todo_col().find_one(
        {"guild_id": str(guild_id), "kind": kind, "dedupe": key, "status": OPEN}
    )
    if existing:
        return None

    created = now()
    document = {
        "_id": new_id(),
        "guild_id": str(guild_id),
        "kind": kind,
        "dedupe": key,
        "subject": subject or {},
        "detail": text(detail),
        "payload": payload or {},
        "actions": actions or ["dismiss"],
        "created_at": created,
        "deadline_at": created + deadline_seconds if deadline_seconds > 0 else 0,
        "default_action": default_action,
        "status": OPEN,
        "resolution": None,
        "expires_at": _expiry(),
    }

    await db.todo_col().insert_one(document)
    broker.publish(str(guild_id), "todoRaised", {"id": document["_id"], "kind": kind})
    return document


async def resolve(
    guild_id: str,
    item_id: str,
    action: str,
    *,
    by_id: str,
    by_username: str,
    status: str = COMPLETED,
) -> dict | None:
    """Claim an open item. Returns None when someone else already took it.

    The `status: OPEN` filter is what makes this safe with several workers and
    with the deadline sweep racing a staff member's click.
    """
    if not db.available():
        return None

    document = await db.todo_col().find_one_and_update(
        {"_id": item_id, "guild_id": str(guild_id), "status": OPEN},
        {
            "$set": {
                "status": status,
                "resolution": {
                    "action": action,
                    "by_id": str(by_id),
                    "by_username": by_username,
                    "at": now(),
                },
            }
        },
        return_document=True,
    )
    if document is None:
        return None

    broker.publish(str(guild_id), "todoResolved", {"id": item_id, "action": action})
    return document


# Actions that reach into the game. Anything else only moves the item.
COMMANDS = {"kick": ":kick {target}", "ban": ":ban {target}"}

ACTIONS = ("dismiss", "complete", "kick", "ban")


class Outcome(NamedTuple):
    ok: bool
    message: str
    target: str
    status: int


async def execute(document: dict, action: str) -> Outcome:
    """Carry out a resolved item's action, if it has one.

    Shared by the route and the deadline sweep so a staff member's Ban and an
    automatic Ban go through exactly the same path. The target is returned
    because the caller logs it, and it has to be the one actually sent.
    """
    template = COMMANDS.get(action)
    if not template:
        return Outcome(True, "", "", 200)

    subject = document.get("subject") or {}
    # `:ban` wants the Roblox id, `:kick` wants the username.
    target = text(subject.get("roblox_id")) if action == "ban" else ""
    target = target or text(subject.get("name"))
    if not target:
        return Outcome(False, "That item has no player to act on.", "", 400)

    status, reply = await prc.run_command(
        text(document.get("guild_id")), template.format(target=target)
    )
    if status != 200:
        return Outcome(False, text(reply.get("message")) or "That action failed.", target, status)

    return Outcome(True, "", target, 200)


async def reopen(guild_id: str, item_id: str) -> None:
    """Hand a claimed item back after the action behind it failed."""
    if not db.available():
        return

    await db.todo_col().update_one(
        {"_id": item_id, "guild_id": str(guild_id)},
        {"$set": {"status": OPEN, "resolution": None}},
    )
    broker.publish(str(guild_id), "todoRaised", {"id": item_id, "kind": "reopened"})


async def claim_due(moment: int | None = None) -> list[dict]:
    """Every open item whose deadline has passed, claimed one at a time.

    Each claim is its own conditional update, so exactly one caller can ever
    act on a given item no matter how many workers are sweeping.
    """
    if not db.available():
        return []

    cutoff = moment if moment is not None else now()
    cursor = db.todo_col().find(
        {"status": OPEN, "deadline_at": {"$gt": 0, "$lte": cutoff}}
    ).limit(50)

    claimed = []
    for document in await cursor.to_list(length=50):
        taken = await db.todo_col().find_one_and_update(
            {"_id": document["_id"], "status": OPEN},
            {
                "$set": {
                    "status": EXPIRED,
                    "resolution": {
                        "action": text(document.get("default_action"), "dismiss"),
                        "by_id": "",
                        "by_username": "Auto",
                        "at": now(),
                    },
                }
            },
            return_document=True,
        )
        if taken is not None:
            claimed.append(taken)

    return claimed


# Kinds that also reach staff in Discord. Both surfaces show one incident and
# answering either closes the other.
ANNOUNCED = ("rdm", "sniper_rdm", "rejoin")


async def announce(document: dict) -> None:
    """Tell the bot to post or update this item's Discord alert."""
    if text(document.get("kind")) not in ANNOUNCED:
        return
    if not botipc.configured():
        return

    subject = document.get("subject") or {}
    resolution = document.get("resolution") or None

    await botipc.notify(
        "/send_panel_alert",
        {
            "guild_id": int(text(document.get("guild_id")) or 0),
            "item_id": text(document.get("_id")),
            "kind": text(document.get("kind")),
            "status": text(document.get("status"), OPEN),
            "detail": text(document.get("detail")),
            "subject": {
                "roblox_id": text(subject.get("roblox_id")),
                "name": text(subject.get("name"), "Unknown"),
            },
            "payload": document.get("payload") or {},
            "actions": [text(entry) for entry in document.get("actions") or []],
            "resolution": resolution,
        },
    )


async def answer(
    guild_id: str,
    item_id: str,
    action: str,
    *,
    by_id: str,
    by_username: str,
) -> tuple[int, str]:
    """Claim and carry out one item. Shared by the panel and Discord.

    Returns an HTTP status and a message. The claim happens before the in-game
    command so two people answering at once cannot both reach ER:LC, and a
    failed command hands the item straight back.
    """
    if action not in ACTIONS:
        return 400, "Unknown action."

    claimed = await resolve(
        guild_id,
        item_id,
        action,
        by_id=by_id,
        by_username=by_username,
        status=DISMISSED if action == "dismiss" else COMPLETED,
    )
    if claimed is None:
        return 409, "Another staff member already answered that."

    outcome = await execute(claimed, action)
    if not outcome.ok:
        await reopen(guild_id, item_id)
        return (429 if outcome.status == 429 else 400), outcome.message

    if outcome.target:
        await db.panel_commands_col().insert_one(
            {
                "_id": new_id(),
                "guild_id": str(guild_id),
                "command": action,
                "target": outcome.target,
                "by": by_username,
                "by_id": str(by_id),
                "epoch": now(),
            }
        )

    await announce({**claimed, "status": DISMISSED if action == "dismiss" else COMPLETED,
                    "resolution": {"action": action, "by_id": str(by_id),
                                   "by_username": by_username, "at": now()}})

    return 200, "Item handled."


async def _native(guild_id: str) -> tuple[list[dict], list[dict]]:
    if not db.available():
        return [], []

    open_cursor = (
        db.todo_col()
        .find({"guild_id": str(guild_id), "status": OPEN})
        .sort("created_at", -1)
        .limit(OPEN_LIMIT)
    )
    done_cursor = (
        db.todo_col()
        .find(
            {
                "guild_id": str(guild_id),
                "status": {"$in": list(RESOLVED)},
                "resolution.at": {"$gte": now() - DONE_WINDOW},
            }
        )
        .sort("resolution.at", -1)
        .limit(DONE_LIMIT)
    )

    return (
        [serialise(entry) for entry in await open_cursor.to_list(length=OPEN_LIMIT)],
        [serialise(entry) for entry in await done_cursor.to_list(length=DONE_LIMIT)],
    )


def _request_item(document: dict) -> dict:
    acked = [str(entry) for entry in document.get("acked") or []]
    by = document.get("acked_by") or []
    first = by[0] if isinstance(by, list) and by else {}

    return {
        "id": text(document.get("_id")),
        "source": "request",
        "kind": "staff_call",
        "subject": {
            "id": text(document.get("user_id")),
            "name": text(document.get("username"), "Unknown"),
            "avatar": text(document.get("avatar")),
        },
        "detail": text(document.get("reason"), "No reason given"),
        "payload": {"answering": len(acked)},
        "created_at": integer(document.get("created_at")),
        "deadline_at": 0,
        "default_action": "respond",
        "actions": ["respond"],
        "status": COMPLETED if acked else OPEN,
        "resolution": {
            "action": "respond",
            "by_id": text(first.get("id")),
            "by_username": text(first.get("username"), "a staff member"),
            "at": integer(first.get("at")) or integer(document.get("created_at")),
        }
        if acked
        else None,
    }


def _priority_item(document: dict) -> dict:
    status = text(document.get("status"), "pending")
    reviewed = status in ("accepted", "denied")

    return {
        "id": text(document.get("_id")),
        "source": "priority",
        "kind": "priority",
        "subject": {
            "id": text(document.get("user_id")),
            "name": text(document.get("username"), "Unknown"),
            "avatar": text(document.get("avatar")),
        },
        "detail": text(document.get("reason"), "No reason given"),
        "payload": {"players": [str(entry) for entry in document.get("players") or []]},
        "created_at": integer(document.get("created_at")),
        "deadline_at": 0,
        "default_action": "accept",
        # Accepting needs a duration and an announcement, so the review itself
        # stays in the Priorities panel. This entry is here for visibility.
        "actions": [],
        "status": COMPLETED if reviewed else OPEN,
        "resolution": {
            "action": status,
            "by_id": text(document.get("reviewed_by")),
            "by_username": text(document.get("reviewed_by_name"), "a staff member"),
            "at": integer(document.get("reviewed_at")),
        }
        if reviewed
        else None,
    }


async def feed(guild_id: str) -> dict:
    """Open work and recently finished work, newest first."""
    native_open, native_done = await _native(guild_id)

    requests: list[dict] = []
    priorities: list[dict] = []

    if db.available():
        request_rows = await (
            db.staff_requests_col()
            .find({"guild_id": str(guild_id), "created_at": {"$gte": now() - REQUEST_WINDOW}})
            .sort("created_at", -1)
            .limit(OPEN_LIMIT)
            .to_list(length=OPEN_LIMIT)
        )
        requests = [_request_item(entry) for entry in request_rows]

        priority_rows = await (
            db.priorities_col()
            .find({"guild_id": str(guild_id), "status": {"$ne": "expired"}})
            .sort("created_at", -1)
            .limit(OPEN_LIMIT)
            .to_list(length=OPEN_LIMIT)
        )
        priorities = [_priority_item(entry) for entry in priority_rows]

    merged = requests + priorities
    cutoff = now() - DONE_WINDOW

    items_open = native_open + [entry for entry in merged if entry["status"] == OPEN]
    items_done = native_done + [
        entry
        for entry in merged
        if entry["status"] != OPEN and (entry["resolution"] or {}).get("at", 0) >= cutoff
    ]

    items_open.sort(key=lambda entry: entry["created_at"], reverse=True)
    items_done.sort(key=lambda entry: (entry["resolution"] or {}).get("at", 0), reverse=True)

    return {"open": items_open, "done": items_done[:DONE_LIMIT]}
