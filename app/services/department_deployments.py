"""Department deployments: a host announcing one, and who attended it.

A department's deployment settings live on its document under `deployments`.
Each deployment is one document in `panel_department_deployments`, numbered per
department, with the members who pressed Attending on its announcement. Only
one deployment runs at a time in a department.

Hosted and attended deployments count towards weekly quotas over the same week
as shift time. A deployment taken off quota stays on file but stops counting
for its host and its attendees.

The announcement is the bot's to post and edit, so every change is sent to it.
Starting one waits for the bot, which hands back the message it posted.
"""

import logging
from typing import Any

from pymongo import ReturnDocument

from app.core import db
from app.core.util import integer, new_id, now, text
from app.services import botipc

logger = logging.getLogger(__name__)

MAX_TITLE = 200
MAX_MESSAGE = 2000
MAX_QUOTA = 50
MAX_COOLDOWN = 24 * 60
MAX_ATTENDEES = 200
DEFAULT_TITLE = "{department} Deployment"
DEFAULT_MESSAGE = "{host} is hosting a deployment. Press Attending if you are joining."


class DeploymentError(ValueError):
    pass


# --- settings ----------------------------------------------------------------


def settings(document: dict) -> dict:
    raw = document.get("deployments") if isinstance(document.get("deployments"), dict) else {}
    return {
        "channel": text(raw.get("channel")),
        "ping_role": text(raw.get("ping_role")),
        "log_channel": text(raw.get("log_channel")),
        "title": text(raw.get("title")) or DEFAULT_TITLE,
        "message": text(raw.get("message")) or DEFAULT_MESSAGE,
        "image_url": text(raw.get("image_url")),
        "host_quota": min(MAX_QUOTA, max(0, integer(raw.get("host_quota")))),
        "attend_quota": min(MAX_QUOTA, max(0, integer(raw.get("attend_quota")))),
        "request_channel": text(raw.get("request_channel")),
        "request_ping_role": text(raw.get("request_ping_role")),
        "request_cooldown": min(MAX_COOLDOWN, max(0, integer(raw.get("request_cooldown"), 30))),
    }


def clean_settings(value: Any, role_ids: set[str], channel_ids: set[str]) -> dict:
    """Validated deployment settings, or raises ValueError."""
    raw = value if isinstance(value, dict) else {}

    for key in ("channel", "log_channel", "request_channel"):
        channel = text(raw.get(key))
        if channel and channel not in channel_ids:
            raise ValueError("A deployment channel is not in the department server.")
    for key in ("ping_role", "request_ping_role"):
        role = text(raw.get(key))
        if role and role not in role_ids:
            raise ValueError("A deployment ping role is not in the department server.")

    image = text(raw.get("image_url")).strip()
    if image and not image.startswith("https://"):
        raise ValueError("The deployment image has to be an https link.")

    return {
        "channel": text(raw.get("channel")),
        "ping_role": text(raw.get("ping_role")),
        "log_channel": text(raw.get("log_channel")),
        "title": text(raw.get("title")).strip()[:MAX_TITLE],
        "message": text(raw.get("message")).strip()[:MAX_MESSAGE],
        "image_url": image[:500],
        "host_quota": min(MAX_QUOTA, max(0, integer(raw.get("host_quota")))),
        "attend_quota": min(MAX_QUOTA, max(0, integer(raw.get("attend_quota")))),
        "request_channel": text(raw.get("request_channel")),
        "request_ping_role": text(raw.get("request_ping_role")),
        "request_cooldown": min(MAX_COOLDOWN, max(0, integer(raw.get("request_cooldown")))),
    }


# --- deployments -------------------------------------------------------------


def serialise(deployment: dict) -> dict:
    return {
        "id": str(deployment.get("_id", "")),
        "number": integer(deployment.get("number")),
        "host_id": text(deployment.get("host_id")),
        "started_at": integer(deployment.get("started_at")),
        "ended_at": integer(deployment.get("ended_at")),
        "ended_by": text(deployment.get("ended_by")),
        "attendees": [
            {"user_id": text(entry.get("user_id")), "at": integer(entry.get("at"))}
            for entry in deployment.get("attendees") or []
            if isinstance(entry, dict)
        ],
        "excluded": bool(deployment.get("excluded")),
        "excluded_by": text(deployment.get("excluded_by")),
        "channel_id": text(deployment.get("channel_id")),
        "message_id": text(deployment.get("message_id")),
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
        {"$inc": {"deployment_counter": 1}},
        projection={"deployment_counter": 1},
        return_document=ReturnDocument.AFTER,
    )
    return integer((updated or {}).get("deployment_counter"), 1)


async def _send(document: dict, event: str, deployment: dict, by: str, wait: bool = False) -> dict:
    payload = {
        "guild_id": text(document.get("guild_id")),
        "by": str(by),
        "event": event,
        "settings": settings(document),
        "department": _department(document),
        "deployment": serialise(deployment),
    }
    if not wait:
        await botipc.notify("/department_deployment", payload)
        return {}
    status, body = await botipc.post("/department_deployment", payload)
    return body if status == 200 else {}


async def active(department_id: str) -> dict | None:
    return await db.department_deployments_col().find_one({"department_id": str(department_id), "ended_at": 0})


async def find(department_id: str, deployment_id: str) -> dict | None:
    return await db.department_deployments_col().find_one(
        {"_id": str(deployment_id), "department_id": str(department_id)}
    )


async def start(document: dict, host_id: str) -> dict:
    department_id = text(document.get("_id"))
    if not text(document.get("guild_id")):
        raise DeploymentError("This department has no Discord server linked yet.")
    if await active(department_id):
        raise DeploymentError("A deployment is already running. End it before starting another.")

    deployment = {
        "_id": new_id(),
        "department_id": department_id,
        "guild_id": text(document.get("guild_id")),
        "number": await _number(document),
        "host_id": str(host_id),
        "started_at": now(),
        "ended_at": 0,
        "ended_by": "",
        "attendees": [],
        "excluded": False,
        "excluded_by": "",
        "channel_id": "",
        "message_id": "",
    }
    await db.department_deployments_col().insert_one(deployment)

    posted = await _send(document, "start", deployment, host_id, wait=True)
    channel_id, message_id = text(posted.get("channel_id")), text(posted.get("message_id"))
    if channel_id.isdigit() and message_id.isdigit():
        deployment = {**deployment, "channel_id": channel_id, "message_id": message_id}
        await db.department_deployments_col().update_one(
            {"_id": deployment["_id"]}, {"$set": {"channel_id": channel_id, "message_id": message_id}}
        )
    return deployment


async def end(document: dict, by: str, deployment_id: str = "") -> dict:
    department_id = text(document.get("_id"))
    deployment = await find(department_id, deployment_id) if deployment_id else await active(department_id)
    if not deployment or integer(deployment.get("ended_at")):
        raise DeploymentError("No deployment is running.")

    moment = now()
    updated = await db.department_deployments_col().find_one_and_update(
        {"_id": deployment["_id"], "ended_at": 0},
        {"$set": {"ended_at": moment, "ended_by": str(by)}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise DeploymentError("That deployment has already ended.")
    await _send(document, "end", updated, by)
    return updated


async def attend(document: dict, user_id: str, deployment_id: str = "") -> tuple[dict, bool]:
    """Marks somebody attending, or takes them off if they already were.

    Returns the deployment and whether they are now attending.
    """
    department_id = text(document.get("_id"))
    deployment = await find(department_id, deployment_id) if deployment_id else await active(department_id)
    if not deployment:
        raise DeploymentError("That deployment no longer exists.")
    if integer(deployment.get("ended_at")):
        raise DeploymentError("That deployment has ended.")
    if text(deployment.get("host_id")) == str(user_id):
        raise DeploymentError("You are hosting this deployment.")

    listed = any(text(entry.get("user_id")) == str(user_id) for entry in deployment.get("attendees") or [])
    if listed:
        change = {"$pull": {"attendees": {"user_id": str(user_id)}}}
    else:
        if len(deployment.get("attendees") or []) >= MAX_ATTENDEES:
            raise DeploymentError("This deployment is full.")
        change = {"$push": {"attendees": {"user_id": str(user_id), "at": now()}}}

    updated = await db.department_deployments_col().find_one_and_update(
        {"_id": deployment["_id"], "ended_at": 0}, change, return_document=ReturnDocument.AFTER
    )
    if not updated:
        raise DeploymentError("That deployment has ended.")
    await _send(document, "update", updated, user_id)
    return updated, not listed


async def remove_attendee(document: dict, deployment_id: str, user_id: str, by: str) -> dict:
    updated = await db.department_deployments_col().find_one_and_update(
        {"_id": str(deployment_id), "department_id": text(document.get("_id"))},
        {"$pull": {"attendees": {"user_id": str(user_id)}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise DeploymentError("That deployment no longer exists.")
    await _send(document, "update", updated, by)
    return updated


async def set_excluded(document: dict, deployment_id: str, excluded: bool, by: str) -> dict:
    deployment = await find(text(document.get("_id")), deployment_id)
    if not deployment:
        raise DeploymentError("That deployment no longer exists.")
    if bool(deployment.get("excluded")) == excluded:
        raise DeploymentError("That deployment is already off quota." if excluded else "That deployment already counts.")

    changes = {"excluded": excluded, "excluded_by": str(by) if excluded else ""}
    await db.department_deployments_col().update_one({"_id": deployment["_id"]}, {"$set": changes})
    deployment = {**deployment, **changes}
    await _send(document, "exclude" if excluded else "include", deployment, by)
    return deployment


async def request(document: dict, user_id: str) -> int:
    """Asks for a deployment. Returns when the next one may be asked for."""
    department_id = text(document.get("_id"))
    if not text(document.get("guild_id")):
        raise DeploymentError("This department has no Discord server linked yet.")
    if await active(department_id):
        raise DeploymentError("A deployment is already running.")

    config = settings(document)
    if not config["request_channel"] and not config["channel"]:
        raise DeploymentError("This department has nowhere to post deployment requests yet.")

    moment = now()
    cooldown = config["request_cooldown"] * 60
    claimed = await db.departments_col().find_one_and_update(
        {
            "_id": document["_id"],
            "$or": [
                {"deployment_requested_at": {"$exists": False}},
                {"deployment_requested_at": {"$lte": moment - cooldown}},
            ],
        },
        {"$set": {"deployment_requested_at": moment, "deployment_requested_by": str(user_id)}},
    )
    if not claimed:
        latest = await db.departments_col().find_one({"_id": document["_id"]}, {"deployment_requested_at": 1})
        ready = integer((latest or {}).get("deployment_requested_at")) + cooldown
        minutes = max(1, -(-(ready - moment) // 60))
        raise DeploymentError(
            f"A deployment was asked for recently. You can ask again in {minutes} minute{'' if minutes == 1 else 's'}."
        )

    await botipc.notify(
        "/department_deployment",
        {
            "guild_id": text(document.get("guild_id")),
            "by": str(user_id),
            "event": "request",
            "settings": config,
            "department": _department(document),
            "deployment": {},
        },
    )
    return moment + cooldown


def request_ready(document: dict) -> int:
    """When a deployment may next be asked for, 0 if it may be now."""
    ready = integer(document.get("deployment_requested_at")) + settings(document)["request_cooldown"] * 60
    return ready if ready > now() else 0


async def history(department_id: str, before: int = 0, limit: int = 25) -> list[dict]:
    """Ended deployments, newest first."""
    query: dict = {"department_id": str(department_id), "ended_at": {"$gt": 0}}
    if before:
        query["started_at"] = {"$lt": before}
    cursor = db.department_deployments_col().find(query).sort("started_at", -1)
    return await cursor.to_list(length=limit)


async def totals(department_id: str, begin: int, finish: int) -> dict[str, dict]:
    """Deployments hosted and attended per member, off quota ones left out."""
    found: dict[str, dict] = {}
    async for deployment in db.department_deployments_col().find(
        {
            "department_id": str(department_id),
            "started_at": {"$gte": begin, "$lt": finish},
            "excluded": {"$ne": True},
        }
    ):
        host = text(deployment.get("host_id"))
        found.setdefault(host, {"hosted": 0, "attended": 0})["hosted"] += 1
        for entry in deployment.get("attendees") or []:
            user_id = text(entry.get("user_id"))
            if user_id and user_id != host:
                found.setdefault(user_id, {"hosted": 0, "attended": 0})["attended"] += 1
    return found
