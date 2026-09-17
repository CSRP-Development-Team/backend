import logging

from fastapi import APIRouter, Path
from fastapi.responses import JSONResponse

from app.core import db
from app.core.util import integer, is_snowflake, jsonable
from app.services import discord, settings as settings_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["overview"])

# The dashboard saves these through SaveServerSettings under `server_overview`,
# so the public page has to read them from the same place.
DEFAULTS = {
    "enabled": True,
    "tagline": "",
    "accent": "blue",
    "banner": "",
    "join_button": True,
    "links": [],
    "panels": {
        "players": True,
        "teams": True,
        "activity": True,
        "vehicles": True,
        "moderations": True,
        "priorities": False,
    },
}


async def overview_settings(guild_id: str) -> dict:
    stored = await settings_service.load(guild_id)
    configured = stored.get("server_overview") or {}

    merged = {**DEFAULTS, **configured}
    merged["panels"] = {**DEFAULTS["panels"], **(configured.get("panels") or {})}
    return jsonable(merged)


@router.get("/Overview/PublicGuilds")
async def public_guilds() -> dict:
    """Guild IDs with a public server page, used to build the sitemap."""
    if not db.available():
        return {"guilds": []}

    cursor = db.settings_col().find(
        {"server_overview.enabled": True}, {"_id": 1}
    )
    documents = await cursor.to_list(length=None)
    return {"guilds": [str(entry["_id"]) for entry in documents if is_snowflake(entry["_id"])]}


@router.get("/{guild_id}/GetServerOverview")
async def server_overview(guild_id: str = Path()):
    """Public: the server page is reachable without a session."""
    if not is_snowflake(guild_id):
        return JSONResponse({"message": "Unknown server."}, status_code=404)

    return await overview_settings(guild_id)


@router.get("/{guild_id}/GetGuildInformation")
async def guild_information(guild_id: str = Path()):
    if not is_snowflake(guild_id):
        return JSONResponse({"message": "Unknown server."}, status_code=404)

    guild = await discord.get_guild(guild_id)
    if not guild:
        return JSONResponse({"message": "Unknown server."}, status_code=404)

    return {
        "ID": str(guild.get("id", guild_id)),
        "Name": guild.get("name", "Unknown Server"),
        "Description": guild.get("description") or "",
        "Icon": guild.get("icon") or "",
        "Banner": guild.get("banner") or "",
        "MemberCount": integer(guild.get("approximate_member_count")),
    }
