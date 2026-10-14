"""Department records: promotions, demotions and infractions.

Every rank change and infraction is one document in `panel_department_records`,
numbered per department. Roles are worked out here from the member's live
roles and stored on the record, so revoking an infraction puts back exactly
what it took. The bot applies the roles, posts the log and DMs the member.

Outside the department's owners (management of the main server or of the
department server), somebody can only act on members ranked below them, and
only promote up to the rank below their own.
"""

import logging
from typing import Any

from pymongo import ReturnDocument

from app.core import db
from app.core.util import integer, new_id, now, text
from app.services import botipc, departments, discord

logger = logging.getLogger(__name__)

MAX_TYPES = 25
MAX_REASON = 1000


class RecordError(ValueError):
    pass


def _ids(value: Any) -> list[str]:
    return [str(entry) for entry in value or [] if str(entry).isdigit()]


# --- settings ----------------------------------------------------------------


def _type(entry: dict) -> dict:
    return {
        "id": text(entry.get("id")),
        "name": text(entry.get("name")),
        "add_roles": _ids(entry.get("add_roles")),
        "remove_roles": _ids(entry.get("remove_roles")),
        "strip_ranks": bool(entry.get("strip_ranks")),
    }


def settings(document: dict) -> dict:
    raw = document.get("records") if isinstance(document.get("records"), dict) else {}
    return {
        "promotion_channel": text(raw.get("promotion_channel")),
        "infraction_channel": text(raw.get("infraction_channel")),
        "dm_members": raw.get("dm_members") is not False,
        "types": [_type(entry) for entry in raw.get("types") or [] if isinstance(entry, dict) and text(entry.get("id"))],
    }


def clean_settings(value: Any, role_ids: set[str], channel_ids: set[str]) -> dict:
    """Validated record settings, or raises ValueError."""
    raw = value if isinstance(value, dict) else {}

    channels = {}
    for key in ("promotion_channel", "infraction_channel"):
        channel = text(raw.get(key))
        if channel and channel not in channel_ids:
            raise ValueError("A log channel is not in the department server.")
        channels[key] = channel

    types = []
    for entry in raw.get("types") or []:
        if not isinstance(entry, dict):
            continue
        name = text(entry.get("name")).strip()[:50]
        if not name:
            raise ValueError("Every infraction type needs a name.")
        cleaned = _type({**entry, "id": text(entry.get("id")) or new_id(), "name": name})
        cleaned["add_roles"] = [role for role in cleaned["add_roles"] if role in role_ids]
        cleaned["remove_roles"] = [role for role in cleaned["remove_roles"] if role in role_ids]
        types.append(cleaned)
        if len(types) > MAX_TYPES:
            raise ValueError(f"A department can have up to {MAX_TYPES} infraction types.")

    return {**channels, "dm_members": bool(raw.get("dm_members")), "types": types}


# --- standing ----------------------------------------------------------------


def _ranks(document: dict) -> list[dict]:
    return [rank for rank in document.get("ranks") or [] if isinstance(rank, dict) and text(rank.get("role_id"))]


def rank_of(document: dict, roles: set[str]) -> tuple[int, dict | None]:
    """The highest rank among `roles`, as its place on the ladder (0 is the top)."""
    ranks = _ranks(document)
    for index, rank in enumerate(ranks):
        if text(rank.get("role_id")) in roles:
            return index, rank
    return len(ranks), None


async def live_roles(document: dict, user_id: str) -> set[str] | None:
    """The member's roles right now, or None if they are not in the server."""
    guild_id = text(document.get("guild_id"))
    profiles = await botipc.member_profiles(guild_id, user_ids=[str(user_id)])
    if profiles is not None:
        profile = profiles.get(str(user_id))
        return set(profile.get("roles") or []) if profile else None

    member = await discord.get_member(guild_id, str(user_id))
    return {str(role) for role in member.get("roles") or []} if member else None


async def _standing(document: dict, actor_id: str, target_id: str) -> dict:
    """Whether the actor outranks the target, with both of their places."""
    if str(actor_id) == str(target_id):
        raise RecordError("You cannot do that to yourself.")

    target_roles = await live_roles(document, target_id)
    if target_roles is None:
        raise RecordError("That member is not in the department server.")
    target_index, target_rank = rank_of(document, target_roles)

    owner = await departments.is_owner(document, actor_id)
    actor_index = -1
    if not owner:
        actor_roles = await live_roles(document, actor_id) or set()
        actor_index, _ = rank_of(document, actor_roles)
        if actor_index >= len(_ranks(document)):
            raise RecordError("You need a rank in the department to do that.")
        if target_index <= actor_index:
            raise RecordError("You can only act on members ranked below you.")

    return {
        "owner": owner,
        "actor_index": actor_index,
        "target_roles": target_roles,
        "target_index": target_index,
        "target_rank": target_rank,
    }


async def allowed_ranks(document: dict, actor_id: str) -> list[dict]:
    """Ranks this person may promote or demote somebody to."""
    ranks = _ranks(document)
    if await departments.is_owner(document, actor_id):
        return ranks
    index, _ = rank_of(document, await live_roles(document, actor_id) or set())
    return ranks[index + 1 :]


# --- records -----------------------------------------------------------------


def serialise(record: dict) -> dict:
    appeal = record.get("appeal") if isinstance(record.get("appeal"), dict) else None
    return {
        "id": str(record.get("_id", "")),
        "number": integer(record.get("number")),
        "user_id": text(record.get("user_id")),
        "kind": text(record.get("kind")),
        "from_rank": text(record.get("from_rank")),
        "to_rank": text(record.get("to_rank")),
        "type_id": text(record.get("type_id")),
        "type_name": text(record.get("type_name")),
        "reason": text(record.get("reason")),
        "issued_by": text(record.get("issued_by")),
        "issued_at": integer(record.get("issued_at")),
        "revoked": bool(record.get("revoked")),
        "revoked_by": text(record.get("revoked_by")),
        "revoked_at": integer(record.get("revoked_at")),
        "revoke_reason": text(record.get("revoke_reason")),
        "appeal": (
            {
                "reason": text(appeal.get("reason")),
                "at": integer(appeal.get("at")),
                "status": text(appeal.get("status")) or "pending",
                "decided_by": text(appeal.get("decided_by")),
                "decided_at": integer(appeal.get("decided_at")),
                "decision_reason": text(appeal.get("decision_reason")),
            }
            if appeal
            else None
        ),
    }


def _reason(value: Any) -> str:
    reason = text(value).strip()[:MAX_REASON]
    if not reason:
        raise RecordError("Give a reason.")
    return reason


async def _number(document: dict) -> int:
    updated = await db.departments_col().find_one_and_update(
        {"_id": document["_id"]},
        {"$inc": {"record_counter": 1}},
        projection={"record_counter": 1},
        return_document=ReturnDocument.AFTER,
    )
    return integer((updated or {}).get("record_counter"), 1)


async def _push(document: dict, event: str, record: dict, add: list[str], remove: list[str], by: str) -> None:
    config = settings(document)
    channel = config["promotion_channel"] if record.get("kind") in ("promotion", "demotion") else config["infraction_channel"]
    await botipc.notify(
        "/department_record",
        {
            "guild_id": text(document.get("guild_id")),
            "user_id": text(record.get("user_id")),
            "by": str(by),
            "event": event,
            "add_roles": add,
            "remove_roles": remove,
            "log_channel": channel,
            "dm": config["dm_members"],
            "department": {
                "name": text(document.get("name")),
                "short_name": text(document.get("short_name")),
                "colour": text(document.get("colour")),
            },
            "record": serialise(record),
        },
    )


async def change_rank(document: dict, actor_id: str, target_id: str, rank_id: str, reason: Any) -> dict:
    """Promote or demote. `rank_id` of "down" means one rank below their current one."""
    reason = _reason(reason)
    standing = await _standing(document, actor_id, target_id)
    ranks = _ranks(document)

    if rank_id == "down":
        below = standing["target_index"] + 1
        if standing["target_rank"] is None or below >= len(ranks):
            raise RecordError("They have no lower rank to be demoted to.")
        new_index = below
    else:
        new_index = next((index for index, rank in enumerate(ranks) if text(rank.get("id")) == rank_id), -1)
        if new_index < 0:
            raise RecordError("Pick one of the department's ranks.")

    if new_index == standing["target_index"]:
        raise RecordError("They already hold that rank.")
    if not standing["owner"] and new_index <= standing["actor_index"]:
        raise RecordError("You can only give ranks below your own.")

    new_rank = ranks[new_index]
    rank_roles = {text(rank.get("role_id")) for rank in ranks}
    new_role = text(new_rank.get("role_id"))
    remove = sorted((standing["target_roles"] & rank_roles) - {new_role})
    add = [] if new_role in standing["target_roles"] else [new_role]

    record = {
        "_id": new_id(),
        "number": await _number(document),
        "department_id": text(document.get("_id")),
        "guild_id": text(document.get("guild_id")),
        "user_id": str(target_id),
        "kind": "promotion" if new_index < standing["target_index"] else "demotion",
        "from_rank": text((standing["target_rank"] or {}).get("name")),
        "to_rank": text(new_rank.get("name")),
        "reason": reason,
        "issued_by": str(actor_id),
        "issued_at": now(),
        "roles_added": add,
        "roles_removed": remove,
        "revoked": False,
    }
    await db.department_records_col().insert_one(record)
    await _push(document, record["kind"], record, add, remove, actor_id)
    return record


async def infract(document: dict, actor_id: str, target_id: str, type_id: str, reason: Any) -> dict:
    reason = _reason(reason)
    kind = next((entry for entry in settings(document)["types"] if entry["id"] == type_id), None)
    if not kind:
        raise RecordError("Pick one of the department's infraction types.")

    standing = await _standing(document, actor_id, target_id)
    held = standing["target_roles"]
    taking = set(kind["remove_roles"])
    if kind["strip_ranks"]:
        taking |= {text(rank.get("role_id")) for rank in _ranks(document)}
    remove = sorted(held & taking)
    add = sorted(set(kind["add_roles"]) - held)

    record = {
        "_id": new_id(),
        "number": await _number(document),
        "department_id": text(document.get("_id")),
        "guild_id": text(document.get("guild_id")),
        "user_id": str(target_id),
        "kind": "infraction",
        "type_id": kind["id"],
        "type_name": kind["name"],
        "from_rank": text((standing["target_rank"] or {}).get("name")),
        "reason": reason,
        "issued_by": str(actor_id),
        "issued_at": now(),
        "roles_added": add,
        "roles_removed": remove,
        "revoked": False,
    }
    await db.department_records_col().insert_one(record)
    await _push(document, "infraction", record, add, remove, actor_id)
    return record


async def find(document: dict, record_id: str) -> dict | None:
    return await db.department_records_col().find_one(
        {"_id": str(record_id), "department_id": text(document.get("_id"))}
    )


async def _undo(document: dict, record: dict, actor_id: str, reason: str, event: str, appeal: dict | None = None) -> dict:
    changes: dict = {
        "revoked": True,
        "revoked_by": str(actor_id),
        "revoked_at": now(),
        "revoke_reason": reason,
    }
    if appeal is not None:
        changes["appeal"] = appeal
    await db.department_records_col().update_one({"_id": record["_id"]}, {"$set": changes})
    record = {**record, **changes}
    await _push(document, event, record, list(record.get("roles_removed") or []), list(record.get("roles_added") or []), actor_id)
    return record


async def revoke(document: dict, actor_id: str, record_id: str, reason: Any) -> dict:
    reason = _reason(reason)
    record = await find(document, record_id)
    if not record or record.get("kind") != "infraction":
        raise RecordError("That infraction no longer exists.")
    if record.get("revoked"):
        raise RecordError("That infraction is already revoked.")

    await _standing(document, actor_id, text(record.get("user_id")))
    return await _undo(document, record, actor_id, reason, "revoke")


async def appeal(document: dict, user_id: str, record_id: str, reason: Any) -> dict:
    reason = _reason(reason)
    record = await find(document, record_id)
    if not record or record.get("kind") != "infraction" or text(record.get("user_id")) != str(user_id):
        raise RecordError("That infraction no longer exists.")
    if record.get("revoked"):
        raise RecordError("That infraction is already revoked.")
    if record.get("appeal"):
        raise RecordError("You have already appealed that infraction.")

    entry = {"reason": reason, "at": now(), "status": "pending"}
    await db.department_records_col().update_one({"_id": record["_id"]}, {"$set": {"appeal": entry}})
    record = {**record, "appeal": entry}
    await _push(document, "appeal", record, [], [], user_id)
    return record


async def decide(document: dict, actor_id: str, record_id: str, accept: bool, reason: Any) -> dict:
    reason = _reason(reason)
    record = await find(document, record_id)
    current = (record or {}).get("appeal") or {}
    if not record or text(current.get("status")) != "pending":
        raise RecordError("That appeal has already been decided.")

    await _standing(document, actor_id, text(record.get("user_id")))
    decided = {
        **current,
        "status": "accepted" if accept else "denied",
        "decided_by": str(actor_id),
        "decided_at": now(),
        "decision_reason": reason,
    }
    if accept:
        return await _undo(document, record, actor_id, f"Appeal accepted: {reason}", "appeal_accepted", decided)

    await db.department_records_col().update_one({"_id": record["_id"]}, {"$set": {"appeal": decided}})
    record = {**record, "appeal": decided}
    await _push(document, "appeal_denied", record, [], [], actor_id)
    return record


async def for_member(department_id: str, user_id: str) -> list[dict]:
    cursor = db.department_records_col().find(
        {"department_id": str(department_id), "user_id": str(user_id)}
    ).sort("issued_at", -1)
    return await cursor.to_list(length=500)


async def recent(department_id: str, before: int = 0, limit: int = 50) -> list[dict]:
    query: dict = {"department_id": str(department_id)}
    if before:
        query["issued_at"] = {"$lt": before}
    cursor = db.department_records_col().find(query).sort("issued_at", -1).limit(limit)
    return await cursor.to_list(length=limit)


async def pending_appeals(department_id: str) -> list[dict]:
    cursor = db.department_records_col().find(
        {"department_id": str(department_id), "appeal.status": "pending", "revoked": {"$ne": True}}
    ).sort("appeal.at", 1)
    return await cursor.to_list(length=200)
