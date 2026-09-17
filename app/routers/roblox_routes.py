from fastapi import APIRouter, HTTPException, Path, Query

from app.core.auth import MaybeUser
from app.core.util import text
from app.services import roblox

router = APIRouter(tags=["roblox"])


def _profile(user: dict, thumbnail: str = "") -> dict:
    return {
        "RobloxID": user.get("id"),
        "Username": user.get("name", ""),
        "DisplayName": user.get("displayName", ""),
        "JoinDate": user.get("created", ""),
        "Description": user.get("description", ""),
        "Banned": bool(user.get("isBanned", False)),
        "AvatarURL": thumbnail,
        "ThumbnailURL": thumbnail,
    }


@router.get("/Roblox/UserSearch")
async def user_search(query: str = Query(default="")) -> dict:
    if not query.strip():
        return {"Users": []}

    results = await roblox.search_users(query.strip(), limit=10)
    return {
        "Users": [
            {
                "RobloxID": entry.get("id"),
                "Username": entry.get("name", ""),
                "DisplayName": entry.get("displayName", ""),
            }
            for entry in results
        ]
    }


@router.get("/Roblox/UserComprehensive/{user_id}")
async def user_comprehensive(user_id: str = Path()) -> dict:
    user = await roblox.get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Unknown Roblox user.")

    thumbnails = await roblox.thumbnails([int(user["id"])])
    friends = await roblox.friend_counts(user["id"])

    return {
        "userData": {
            "id": user.get("id"),
            "username": user.get("name", ""),
            "displayName": user.get("displayName", ""),
            "description": user.get("description", ""),
            "joinDate": user.get("created", ""),
            "isBanned": bool(user.get("isBanned", False)),
        },
        "thumbnailURL": thumbnails.get(str(user["id"]), ""),
        "friends": friends,
    }


@router.get("/Roblox/User/Username/{username}")
async def user_by_username(username: str = Path()) -> dict:
    user = await roblox.get_user_by_username(username)
    if not user:
        raise HTTPException(status_code=404, detail="Unknown Roblox user.")

    thumbnails = await roblox.thumbnails([int(user["id"])])
    return _profile(user, thumbnails.get(str(user["id"]), ""))


@router.get("/Roblox/User/{user_id}")
async def user_by_id(user_id: str = Path()) -> dict:
    user = await roblox.get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Unknown Roblox user.")

    thumbnails = await roblox.thumbnails([int(user["id"])])
    return _profile(user, thumbnails.get(str(user["id"]), ""))


@router.post("/Roblox/Thumbnails")
async def thumbnails(body: list[int], user: MaybeUser = None) -> dict:
    """Returns `{robloxId: url}` exactly as the panel's avatar loader expects."""
    ids = [int(entry) for entry in body[:100] if str(entry).isdigit()]
    if not ids:
        return {}
    return await roblox.thumbnails(ids)
