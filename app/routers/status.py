import logging

from fastapi import APIRouter, Path

from app.core.cache import TtlCache
from app.core.util import integer, is_snowflake
from app.services import botipc, discord

logger = logging.getLogger(__name__)

router = APIRouter(tags=["status"])

_shards: TtlCache[dict] = TtlCache(ttl=15)


async def _shard_data() -> dict:
    """Shard pings come from the bot; totals fall back to the Discord API."""

    async def load() -> dict:
        status, body = await botipc.get("/shard_pings")
        pings = body.get("ShardPings") or body.get("shard_pings") or {}
        if status >= 400 or not isinstance(pings, dict):
            pings = {}

        status_body = await botipc.get("/status")
        totals = status_body[1] if status_body[0] < 400 else {}

        guilds = integer(totals.get("guilds"))
        if not guilds:
            guilds = len(await discord.get_bot_guild_ids())

        if not pings and totals.get("ping") is not None:
            pings = {"0": integer(totals.get("ping"))}

        return {
            "ShardPings": {str(key): integer(value) for key, value in pings.items()},
            "TotalGuilds": guilds,
            "TotalUsers": integer(totals.get("users")),
        }

    cached = _shards.get("shards")
    if cached is not None:
        return cached

    value = await _shards.dedupe("shards", load)
    _shards.set("shards", value)
    return value


@router.get("/Status/GetShards")
async def get_shards() -> dict:
    return await _shard_data()


@router.get("/Status/GetUptimeSummary")
async def uptime_summary() -> dict:
    """Health of each dependency, grouped the way the status page rolls up."""
    data = await _shard_data()
    pings = data["ShardPings"].values()
    gateway = "up" if any(ping > 0 for ping in pings) else "down"

    bot_status, _ = await botipc.get("/status")
    api = "up" if bot_status < 400 else "down"

    discord_ok = "up" if await discord.get_bot_profile() else "down"

    return {
        "message": "ok",
        "statusReport": {
            "Gateway": {"gateway": {"serviceId": "gateway", "health": gateway}},
            "Bot API": {"bot": {"serviceId": "bot", "health": api}},
            "Discord API": {"discord": {"serviceId": "discord", "health": discord_ok}},
        },
    }


@router.get("/Status/{guild_id}/GetShard")
async def guild_shard(guild_id: str = Path()) -> dict:
    if not is_snowflake(guild_id):
        return {"ShardID": None}

    data = await _shard_data()
    shard_count = len(data["ShardPings"]) or 1

    return {"ShardID": (int(guild_id) >> 22) % shard_count}
