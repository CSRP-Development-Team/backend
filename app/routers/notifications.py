from fastapi import APIRouter, Path

from app.core import db
from app.core.auth import CurrentUser
from app.core.util import jsonable

router = APIRouter(tags=["notifications"])

LIMIT = 100


@router.get("/Users/Notifications")
async def list_notifications(user: CurrentUser) -> dict:
    if not db.available():
        return {"notifications": []}

    cursor = (
        db.notifications_col()
        .find({"discordId": {"$in": [user.discord_id, "0"]}})
        .sort("time", -1)
        .limit(LIMIT)
    )
    entries = await cursor.to_list(length=LIMIT)

    read_by = f"read_by.{user.discord_id}"
    notifications = []
    for entry in entries:
        document = jsonable(entry)
        document["id"] = str(document.get("id") or document.pop("_id", ""))
        if document.get("discordId") == "0":
            document["read"] = user.discord_id in (entry.get("read_by") or [])
        document.pop("read_by", None)
        document.pop("_id", None)
        notifications.append(document)

    return {"notifications": notifications}


@router.put("/Users/Notifications/ReadAll")
async def read_all(user: CurrentUser) -> dict:
    await db.notifications_col().update_many(
        {"discordId": user.discord_id}, {"$set": {"read": True}}
    )
    await db.notifications_col().update_many(
        {"discordId": "0"}, {"$addToSet": {"read_by": user.discord_id}}
    )
    return {"ok": True}


@router.put("/Users/Notifications/{notification_id}/Read")
async def read_one(user: CurrentUser, notification_id: str = Path()) -> dict:
    await db.notifications_col().update_one(
        {"id": notification_id, "discordId": user.discord_id}, {"$set": {"read": True}}
    )
    await db.notifications_col().update_one(
        {"id": notification_id, "discordId": "0"}, {"$addToSet": {"read_by": user.discord_id}}
    )
    return {"ok": True}


@router.delete("/Users/Notifications/All")
async def clear_all(user: CurrentUser) -> dict:
    await db.notifications_col().delete_many({"discordId": user.discord_id})
    await db.notifications_col().update_many(
        {"discordId": "0"}, {"$addToSet": {"hidden_by": user.discord_id}}
    )
    return {"ok": True}


@router.delete("/Users/Notifications/{notification_id}")
async def clear_one(user: CurrentUser, notification_id: str = Path()) -> dict:
    await db.notifications_col().delete_one({"id": notification_id, "discordId": user.discord_id})
    await db.notifications_col().update_one(
        {"id": notification_id, "discordId": "0"}, {"$addToSet": {"hidden_by": user.discord_id}}
    )
    return {"ok": True}
