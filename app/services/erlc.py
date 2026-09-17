"""Translation layer between the raw PRC API and the shapes the panel reads.

PRC returns players as `"Username:RobloxId"` strings; the frontend wants split
name/id pairs for the live views but the raw strings for the log feeds, so both
forms are produced here rather than in each route.
"""

from typing import Any

from app.core.cache import TtlCache
from app.core.util import integer, now, text
from app.services import prc

_grouped: TtlCache[dict] = TtlCache(ttl=20)

UNCONFIGURED = "This server has not connected an ER:LC server yet."
OFFLINE = "The server is offline or not found."


class ErlcUnavailable(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def split_player(value: Any) -> tuple[str, str]:
    raw = text(value)
    if ":" not in raw:
        return raw, ""
    name, _, user_id = raw.partition(":")
    return name, user_id


def failure(status: int, body: dict) -> ErlcUnavailable:
    message = text(body.get("message")) or text(body.get("error"))

    if status in (401, 403):
        return ErlcUnavailable(400, message or UNCONFIGURED)
    if status in (404, 422):
        return ErlcUnavailable(422, message or OFFLINE)
    if status == 429:
        return ErlcUnavailable(429, message or "ER:LC is rate limiting us, try again shortly.")
    return ErlcUnavailable(502, message or "ER:LC is unavailable right now.")


async def server_status(guild_id: str) -> dict:
    status, body = await prc.server_status(guild_id)
    if status != 200:
        raise failure(status, body)
    return body


async def players(guild_id: str) -> list[dict]:
    status, body = await prc.players(guild_id)
    if status != 200:
        raise failure(status, body if isinstance(body, dict) else {})
    return body


async def grouped(guild_id: str) -> dict:
    """One combined snapshot, cached briefly because PRC rate limits hard."""

    cached = _grouped.get(str(guild_id))
    if cached is not None:
        return cached

    async def load() -> dict:
        info = await server_status(guild_id)

        _, raw_players = await prc.players(guild_id)
        _, raw_joins = await prc.join_logs(guild_id)
        _, raw_vehicles = await prc.vehicles(guild_id)
        _, raw_queue = await prc.queue(guild_id)

        entries = []
        for entry in raw_players or []:
            name, user_id = split_player(entry.get("Player"))
            entries.append(
                {
                    "Name": name,
                    "ID": user_id,
                    "Team": text(entry.get("Team"), "Civilian"),
                    "Permission": text(entry.get("Permission"), "Normal"),
                    "Callsign": text(entry.get("Callsign")),
                }
            )

        joins = []
        for entry in raw_joins or []:
            name, user_id = split_player(entry.get("Player"))
            joins.append(
                {
                    "Name": name,
                    "ID": user_id,
                    "Join": entry.get("Join") is True,
                    "Timestamp": integer(entry.get("Timestamp")),
                }
            )
        joins.sort(key=lambda entry: entry["Timestamp"], reverse=True)

        vehicles = [
            {
                "Name": text(entry.get("Name")),
                "Texture": text(entry.get("Texture")),
                "Owner": text(entry.get("Owner")),
            }
            for entry in raw_vehicles or []
        ]

        queue = list(raw_queue or [])

        return {
            "Name": text(info.get("Name"), "Unnamed server"),
            "JoinKey": text(info.get("JoinKey")),
            "CurrentPlayers": integer(info.get("CurrentPlayers")),
            "MaxPlayers": integer(info.get("MaxPlayers")),
            "QueueCount": len(queue),
            "Queue": queue,
            "OwnerId": str(info.get("OwnerId") or ""),
            "CoOwnerIds": [str(entry) for entry in info.get("CoOwnerIds") or []],
            "AccVerifiedReq": text(info.get("AccVerifiedReq")),
            "TeamBalance": info.get("TeamBalance") is True,
            "Players": entries,
            "JoinLogs": joins,
            "Vehicles": vehicles,
            "FetchedAt": now(),
        }

    value = await _grouped.dedupe(str(guild_id), load)
    _grouped.set(str(guild_id), value)
    return value


def forget(guild_id: str) -> None:
    _grouped.delete(str(guild_id))
    prc.forget_key(guild_id)
