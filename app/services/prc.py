import asyncio
import logging
from typing import Any

import httpx

from app import config
from app.core import db
from app.core.cache import TtlCache
from app.services.http import client

logger = logging.getLogger(__name__)

# ER:LC rate limits hard, so grouped reads are cached briefly and shared.
_server: TtlCache[tuple[int, dict]] = TtlCache(ttl=20)
_keys: TtlCache[str] = TtlCache(ttl=60)


class PrcError(Exception):
    def __init__(self, status: int, body: dict | None = None):
        super().__init__(f"PRC responded {status}")
        self.status = status
        self.body = body or {}

    @property
    def message(self) -> str:
        return str(self.body.get("message") or self.body.get("error") or "")


async def server_key(guild_id: str) -> str | None:
    async def load() -> str | None:
        if not db.available():
            return None
        document = await db.server_keys_col().find_one({"_id": int(guild_id)})
        if not document:
            return None
        return str(document.get("key") or document.get("Key") or "") or None

    return await _keys.fetch(str(guild_id), load)


def forget_key(guild_id: str) -> None:
    _keys.delete(str(guild_id))
    _server.clear()


async def request(
    method: str,
    endpoint: str,
    guild_id: str,
    *,
    data: dict | None = None,
    params: dict | None = None,
    key: str | None = None,
    retries: int = 2,
) -> tuple[int, dict]:
    internal_key = key or await server_key(guild_id)
    if not internal_key:
        return 401, {"message": "This server has no ER:LC server key configured."}

    headers = {"Server-Key": internal_key}
    if config.PRC_API_KEY:
        headers["Authorization"] = config.PRC_API_KEY

    url = endpoint if endpoint.startswith("http") else f"{config.PRC_API_URL}{endpoint}"

    try:
        response = await client("prc").request(
            method, url, headers=headers, params=params, json=data or {}
        )
    except httpx.HTTPError as exc:
        logger.warning("PRC %s %s failed: %s", method, endpoint, exc)
        return 503, {"message": "ER:LC is not responding right now."}

    try:
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    except ValueError:
        body = {}

    if response.status_code in (429, 502) and retries > 0:
        await asyncio.sleep(float(body.get("retry_after", 5)))
        return await request(
            method, endpoint, guild_id, data=data, params=params, key=key, retries=retries - 1
        )

    return response.status_code, body if isinstance(body, dict) else {"data": body}


async def _list(endpoint: str, guild_id: str) -> tuple[int, list]:
    status, body = await request("GET", endpoint, guild_id)
    if isinstance(body, list):
        return status, body
    data = body.get("data")
    return status, data if isinstance(data, list) else []


async def server_status(guild_id: str, key: str | None = None) -> tuple[int, dict]:
    if key:
        return await request("GET", "/server", guild_id, key=key)

    cached = _server.get(str(guild_id))
    if cached is not None:
        return cached

    result = await request("GET", "/server", guild_id)
    if result[0] in (200, 401, 403, 422):
        _server.set(str(guild_id), result)
    return result


async def players(guild_id: str) -> tuple[int, list]:
    return await _list("/server/players", guild_id)


async def queue(guild_id: str) -> tuple[int, list]:
    return await _list("/server/queue", guild_id)


async def vehicles(guild_id: str) -> tuple[int, list]:
    return await _list("/server/vehicles", guild_id)


async def join_logs(guild_id: str) -> tuple[int, list]:
    return await _list("/server/joinlogs", guild_id)


async def kill_logs(guild_id: str) -> tuple[int, list]:
    return await _list("/server/killlogs", guild_id)


async def command_logs(guild_id: str) -> tuple[int, list]:
    return await _list("/server/commandlogs", guild_id)


async def mod_calls(guild_id: str) -> tuple[int, list]:
    return await _list("/server/modcalls", guild_id)


async def bans(guild_id: str) -> tuple[int, dict]:
    status, body = await request("GET", "/server/bans", guild_id)
    return status, body if isinstance(body, dict) else {}


async def run_command(guild_id: str, command: str) -> tuple[int, dict]:
    return await request("POST", "/server/command", guild_id, data={"command": command})
