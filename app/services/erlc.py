"""Translation layer between the raw PRC API and the shapes the panel reads.

PRC returns players as `"Username:RobloxId"` strings; the frontend wants split
name/id pairs for the live views but the raw strings for the log feeds, so both
forms are produced here rather than in each route.

Every read comes from one `prc.snapshot()` call, so building this costs a single
ER:LC request no matter how many sections are asked for.
"""

from typing import Any

from app.core.cache import TtlCache
from app.core.util import integer, now, num, text
from app.services import prc

# Short lived on purpose: `prc.snapshot` already holds the network result, so
# this only absorbs bursts of page loads hitting the same transform.
_grouped: TtlCache[dict] = TtlCache(ttl=5)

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


def read_location(raw: Any) -> dict | None:
    """`Location` as the map needs it, or None when ER:LC left it out.

    Coordinates are map units where 0,0 is the centre of the 3121 wide official
    map image, positive X right and positive Z down.
    """
    if not isinstance(raw, dict):
        return None
    if raw.get("LocationX") is None or raw.get("LocationZ") is None:
        return None

    return {
        "X": num(raw.get("LocationX")),
        "Z": num(raw.get("LocationZ")),
        "Postal": text(raw.get("PostalCode")),
        "Street": text(raw.get("StreetName")),
        "Building": text(raw.get("BuildingNumber")),
    }


def player_entry(entry: dict) -> dict:
    name, user_id = split_player(entry.get("Player"))
    return {
        "Name": name,
        "ID": user_id,
        "Team": text(entry.get("Team"), "Civilian"),
        "Permission": text(entry.get("Permission"), "Normal"),
        "Callsign": text(entry.get("Callsign")),
        "WantedStars": integer(entry.get("WantedStars")),
        "Location": read_location(entry.get("Location")),
    }


def failure(status: int, body: dict) -> ErlcUnavailable:
    message = text(body.get("message")) or text(body.get("error"))

    if status in (401, 403):
        return ErlcUnavailable(400, message or UNCONFIGURED)
    if status in (404, 422):
        return ErlcUnavailable(422, message or OFFLINE)
    if status == 429:
        return ErlcUnavailable(429, message or "ER:LC is rate limiting us, try again shortly.")
    return ErlcUnavailable(502, message or "ER:LC is unavailable right now.")


async def snapshot(guild_id: str) -> dict:
    """The raw live snapshot, raising the frontend's error shape on failure."""
    status, body = await prc.snapshot(guild_id)
    if status != 200:
        raise failure(status, body)
    return body


async def server_status(guild_id: str) -> dict:
    return await snapshot(guild_id)


async def players(guild_id: str) -> list[dict]:
    body = await snapshot(guild_id)
    entries = body.get("Players")
    return entries if isinstance(entries, list) else []


def rows(body: dict, key: str) -> list[dict]:
    value = body.get(key)
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, dict)]


async def grouped(guild_id: str) -> dict:
    """One combined snapshot, cached briefly because PRC rate limits hard."""

    cached = _grouped.get(str(guild_id))
    if cached is not None:
        return cached

    async def load() -> dict:
        info = await snapshot(guild_id)

        entries = [player_entry(entry) for entry in rows(info, "Players")]

        joins = []
        for entry in rows(info, "JoinLogs"):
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
            for entry in rows(info, "Vehicles")
        ]

        raw_queue = info.get("Queue")
        queue = list(raw_queue) if isinstance(raw_queue, list) else []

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
