import logging

from fastapi import APIRouter, Query

from app.core import db, permissions
from app.core.auth import Guild
from app.core.util import integer, now
from app.services.shifts import elapsed

logger = logging.getLogger(__name__)

router = APIRouter(tags=["analytics"])

BUCKET = 1800


@router.get("/{guild_id}/GetAnalytics")
async def analytics(
    context: Guild, start: int = Query(default=0), end: int = Query(default=0)
) -> dict:
    """Half-hourly points combining stored ER:LC samples with Discord activity."""
    context.require(permissions.MODERATOR, permissions.view_key("server-overview"))

    finish = end or now()
    begin = start or finish - 7 * 86_400
    if begin >= finish:
        return {"data": []}

    guild_id = int(context.guild_id)

    samples = []
    if db.available():
        cursor = db.analytics_col().find(
            {"guild_id": guild_id, "timestamp": {"$gte": begin, "$lte": finish}}
        ).sort("timestamp", 1)
        samples = await cursor.to_list(length=None)

    buckets: dict[int, dict] = {}

    def bucket(timestamp: int) -> dict:
        key = timestamp - (timestamp % BUCKET)
        return buckets.setdefault(
            key,
            {
                "timestamp": key,
                "erlc": {"players": {"ingame": 0}, "server": {"queue": 0, "stats": {"kills": 0, "commands": 0}}},
                "discord": {"shifts": {"online": 0}, "moderations": {"total": 0}},
            },
        )

    for sample in samples:
        point = bucket(integer(sample.get("timestamp")))
        erlc = sample.get("erlc") or {}
        point["erlc"]["players"]["ingame"] = max(
            point["erlc"]["players"]["ingame"], integer((erlc.get("players") or {}).get("ingame", sample.get("players")))
        )
        point["erlc"]["server"]["queue"] = max(
            point["erlc"]["server"]["queue"], integer((erlc.get("server") or {}).get("queue", sample.get("queue")))
        )
        stats = (erlc.get("server") or {}).get("stats") or {}
        point["erlc"]["server"]["stats"]["kills"] += integer(stats.get("kills", sample.get("kills")))
        point["erlc"]["server"]["stats"]["commands"] += integer(
            stats.get("commands", sample.get("commands"))
        )

    if db.available():
        moderations = await db.punishments_col().find(
            {"Guild": guild_id, "Epoch": {"$gte": begin, "$lte": finish}}, {"Epoch": 1}
        ).to_list(length=None)
        for entry in moderations:
            bucket(integer(entry.get("Epoch")))["discord"]["moderations"]["total"] += 1

        shifts = await db.shifts_col().find(
            {"Guild": guild_id, "StartEpoch": {"$lte": finish}},
            {"StartEpoch": 1, "EndEpoch": 1, "Breaks": 1, "AddedTime": 1, "RemovedTime": 1},
        ).to_list(length=None)

        for entry in shifts:
            shift_start = integer(entry.get("StartEpoch"))
            shift_end = integer(entry.get("EndEpoch")) or finish
            if shift_end < begin:
                continue
            step = max(begin, shift_start) - (max(begin, shift_start) % BUCKET)
            while step <= min(finish, shift_end):
                bucket(step)["discord"]["shifts"]["online"] += 1
                step += BUCKET

    return {"data": [buckets[key] for key in sorted(buckets)]}
