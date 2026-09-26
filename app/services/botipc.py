import logging
from typing import Any

import httpx

from app import config
from app.services.http import client

logger = logging.getLogger(__name__)


def configured() -> bool:
    return bool(config.BOT_API_URL and config.BOT_API_TOKEN)


async def call(method: str, path: str, payload: Any = None, params: dict | None = None) -> tuple[int, dict]:
    """Call the bot's own FastAPI server (CSRPModeration `utils/api.py`).

    Anything that needs a live gateway connection, such as sending a Discord
    message or editing a member, has to go through the bot process.
    """
    if not configured():
        return 503, {"message": "The bot API is not configured."}

    try:
        response = await client("bot", base_url=config.BOT_API_URL).request(
            method,
            path,
            json=payload,
            params=params,
            headers={"Authorization": config.BOT_API_TOKEN},
        )
    except httpx.HTTPError as exc:
        logger.warning("bot API %s %s failed: %s", method, path, exc)
        return 503, {"message": "The bot is not responding right now, try again shortly."}

    try:
        body = response.json()
    except ValueError:
        body = {}

    if not isinstance(body, dict):
        body = {"data": body}
    if response.status_code >= 400:
        logger.warning("bot API %s %s responded %s", method, path, response.status_code)
    return response.status_code, body


async def post(path: str, payload: Any = None, params: dict | None = None) -> tuple[int, dict]:
    return await call("POST", path, payload, params)


async def get(path: str, params: dict | None = None) -> tuple[int, dict]:
    return await call("GET", path, None, params)


async def member_profiles(
    guild_id: str, role_ids: list[str] | None = None, user_ids: list[str] | None = None
) -> dict[str, dict] | None:
    """Profiles for members by role or by id, from the bot's member cache.

    Returns None if the bot could not answer, so a caller can tell an outage
    from nobody matching.
    """
    status, body = await post(
        "/role_members",
        {
            "guild_id": int(guild_id),
            "role_ids": sorted(role_ids or []),
            "user_ids": sorted(user_ids or []),
        },
    )
    if status != 200:
        logger.warning("member profiles for guild %s unavailable: %s", guild_id, status)
        return None

    return {str(entry.get("id")): entry for entry in body.get("members") or [] if entry.get("id")}


async def notify(path: str, payload: Any = None) -> bool:
    """Best effort push; failures never block the panel action that caused it."""
    status, _ = await post(path, payload)
    return status < 400
