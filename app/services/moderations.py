"""Reads and writes of the bot's `punishments` collection."""

import re
from typing import Any

from bson import ObjectId
from bson.errors import InvalidId

from app.core import db
from app.core.util import epoch_from_snowflake, integer, new_id, now, text
from app.services import discord


def serialise(document: dict, moderator: str = "") -> dict:
    return {
        "ID": str(document.get("ID") or document.get("_id", "")),
        "Snowflake": str(document.get("Snowflake") or document.get("_id", "")),
        "Username": text(document.get("Username"), "Unknown"),
        "UserID": str(document.get("UserID") or ""),
        "Type": text(document.get("Type"), "Unknown"),
        "Reason": text(document.get("Reason"), "No reason given"),
        "Moderator": moderator or text(document.get("Moderator"), "Unknown"),
        "ModeratorID": str(document.get("ModeratorID") or ""),
        "Epoch": integer(document.get("Epoch")),
        "UntilEpoch": integer(document.get("UntilEpoch")),
        "Guild": str(document.get("Guild") or ""),
    }


async def decorate(documents: list[dict]) -> list[dict]:
    """Resolve moderator Discord IDs to usernames in one pass."""
    moderator_ids = {
        str(entry.get("ModeratorID"))
        for entry in documents
        if entry.get("ModeratorID") and not entry.get("Moderator")
    }

    names: dict[str, str] = {}
    for moderator_id in moderator_ids:
        profile = await discord.get_user(moderator_id)
        if profile:
            names[moderator_id] = profile.get("global_name") or profile.get("username") or ""

    return [serialise(entry, names.get(str(entry.get("ModeratorID")), "")) for entry in documents]


def build_query(guild_id: str, params: dict[str, Any]) -> dict:
    query: dict[str, Any] = {"Guild": int(guild_id)}

    if params.get("TypeFilter"):
        query["Type"] = params["TypeFilter"]
    if params.get("Username"):
        query["Username"] = {"$regex": re.escape(str(params["Username"])), "$options": "i"}
    if params.get("UserID"):
        user_id = str(params["UserID"])
        query["UserID"] = int(user_id) if user_id.isdigit() else user_id
    if params.get("ReasonContains"):
        query["Reason"] = {"$regex": re.escape(str(params["ReasonContains"])), "$options": "i"}
    if params.get("BeforeSnowflake"):
        query["Epoch"] = {"$lte": epoch_from_snowflake(params["BeforeSnowflake"])}

    return query


async def create(
    guild_id: str,
    *,
    user_id: str,
    username: str,
    punishment_type: str,
    reason: str,
    moderator_id: str,
    moderator: str,
    until_epoch: int = 0,
) -> dict:
    identifier = new_id()
    document = {
        "_id": identifier,
        "ID": identifier,
        "Snowflake": identifier,
        "UserID": int(user_id) if str(user_id).isdigit() else user_id,
        "Username": username,
        "Type": punishment_type,
        "Reason": reason,
        "Moderator": moderator,
        "ModeratorID": int(moderator_id) if str(moderator_id).isdigit() else moderator_id,
        "Guild": int(guild_id),
        "Epoch": now(),
        "UntilEpoch": integer(until_epoch),
    }

    await db.punishments_col().insert_one(document)
    return document


async def find_one(guild_id: str, moderation_id: str) -> dict | None:
    """One moderation, by whichever identifier the caller has.

    The panel only ever holds strings, because that is what `serialise` sends
    it, while the stored fields are typed: `_id` is an ObjectId and `Snowflake`
    an integer. Matching a string against either finds nothing, so every shape
    the id could take is offered.
    """
    identifier = text(moderation_id)
    if not identifier:
        return None

    candidates: list[dict] = [
        {"_id": identifier},
        {"ID": identifier},
        {"Snowflake": identifier},
    ]

    if identifier.isdigit():
        numeric = int(identifier)
        candidates += [{"_id": numeric}, {"ID": numeric}, {"Snowflake": numeric}]

    try:
        candidates.append({"_id": ObjectId(identifier)})
    except (InvalidId, TypeError):
        pass

    return await db.punishments_col().find_one({"Guild": int(guild_id), "$or": candidates})
