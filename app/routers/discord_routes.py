from fastapi import APIRouter, HTTPException, Path

from app.core.auth import Guild
from app.services import discord

router = APIRouter(tags=["discord"])


@router.get("/Discord/BotProfile")
async def bot_profile() -> dict:
    profile = await discord.get_bot_profile()
    if not profile:
        raise HTTPException(status_code=503, detail="The bot profile is unavailable.")
    return profile


@router.post("/Discord/UserAvatarsWithUsername")
async def user_avatars(body: list[str]) -> dict:
    avatars = []
    for discord_id in body[:100]:
        profile = await discord.get_user(str(discord_id))
        if profile:
            avatars.append(
                {
                    "id": str(discord_id),
                    "username": profile.get("global_name") or profile.get("username") or "unknown",
                    "handle": profile.get("username") or "",
                    "avatar_url": discord.avatar_url(str(discord_id), profile.get("avatar")),
                }
            )
        else:
            avatars.append(
                {
                    "id": str(discord_id),
                    "username": "unknown",
                    "handle": "",
                    "avatar_url": discord.default_avatar(str(discord_id)),
                }
            )

    return {"Avatars": avatars}


@router.get("/{guild_id}/GetServerRoles")
async def server_roles(context: Guild) -> dict:
    roles = await discord.get_roles(context.guild_id)
    return {
        "Roles": [
            {
                "ID": str(role.get("id")),
                "Name": role.get("name", ""),
                "Color": role.get("color", 0),
                "Position": role.get("position", 0),
                "Icon": role.get("icon") or "",
            }
            for role in roles
        ]
    }


@router.get("/{guild_id}/GetServerChannels")
async def server_channels(context: Guild) -> dict:
    channels = await discord.get_channels(context.guild_id)
    return {
        "Channels": [
            {
                "ID": str(channel.get("id")),
                "Name": channel.get("name", ""),
                "Type": channel.get("type", 0),
                "Position": channel.get("position", 0),
            }
            for channel in channels
        ]
    }
