import asyncio
import logging
import time
from dataclasses import dataclass

import httpx

from app import config
from app.core import db
from app.core.cache import TtlCache
from app.services.http import client

logger = logging.getLogger(__name__)

# ER:LC serves every read from one `/server` route with boolean flags, so the
# whole snapshot is fetched in a single request and shared by every accessor.
#
# Five seconds because ER:LC itself only refreshes positions every five to
# seven, so anything shorter re-sends the same dots. At one request per five
# seconds this is six of the hundred requests a thirty second window allows,
# and the limit is per IP, shared with the bot.
SNAPSHOT_TTL = 5.0

_snapshot: TtlCache[tuple[int, dict]] = TtlCache(ttl=SNAPSHOT_TTL)
_keys: TtlCache[str] = TtlCache(ttl=60)

SNAPSHOT_FLAGS = ("Players", "Queue", "JoinLogs", "KillLogs", "CommandLogs", "ModCalls", "Vehicles")

# Bans never moved to v2, so that one read stays on the v1 route.
BANS_URL = "https://api.erlc.gg/v1/server/bans"

# `POST /server/command` carries its own bucket of one request per five seconds.
COMMAND_INTERVAL = 5.0
COMMAND_MAX_WAIT = 6.0

RATE_LIMITED = "ER:LC is rate limiting us, try again shortly."


class PrcError(Exception):
    def __init__(self, status: int, body: dict | None = None):
        super().__init__(f"PRC responded {status}")
        self.status = status
        self.body = body or {}

    @property
    def message(self) -> str:
        return str(self.body.get("message") or self.body.get("error") or "")


@dataclass
class Bucket:
    """What the last response told us about one rate limit bucket."""

    remaining: int = -1
    reset_at: float = 0.0
    blocked_until: float = 0.0


_buckets: dict[str, Bucket] = {}
_command_locks: dict[str, asyncio.Lock] = {}
_command_last: dict[str, float] = {}


def _bucket(name: str) -> Bucket:
    existing = _buckets.get(name)
    if existing is None:
        existing = Bucket()
        _buckets[name] = existing
    return existing


def cooldown(name: str) -> float:
    return max(0.0, _bucket(name).blocked_until - time.monotonic())


def _retry_after(response: httpx.Response) -> float:
    """Seconds to wait after a 429, header first as the API docs require."""
    raw = response.headers.get("Retry-After")
    try:
        if raw is not None:
            return max(1.0, float(raw))
    except (TypeError, ValueError):
        pass

    try:
        body = response.json()
    except ValueError:
        body = {}

    if isinstance(body, dict):
        try:
            return max(1.0, float(body.get("retry_after", 5)))
        except (TypeError, ValueError):
            pass

    return 5.0


def _note_headers(name: str, response: httpx.Response) -> None:
    bucket = _bucket(name)
    headers = response.headers

    try:
        bucket.remaining = int(headers.get("X-RateLimit-Remaining", -1))
    except (TypeError, ValueError):
        bucket.remaining = -1

    try:
        reset = float(headers.get("X-RateLimit-Reset", 0))
    except (TypeError, ValueError):
        reset = 0.0
    bucket.reset_at = reset

    if response.status_code >= 500 and response.headers.get("Retry-After"):
        # ER:LC sends Retry-After with some outages too. Honouring it matters
        # more the more often we poll: otherwise every refresh during the
        # outage is another request into a service that asked us to wait.
        wait = min(_retry_after(response), 120.0)
        bucket.blocked_until = time.monotonic() + wait
        logger.warning("PRC %s answered %s, holding for %.1fs", name, response.status_code, wait)
        return

    if response.status_code != 429:
        # Nothing left in the window, so hold off until it rolls over rather
        # than spending the next request on a guaranteed 429.
        if bucket.remaining == 0 and reset > 0:
            bucket.blocked_until = time.monotonic() + max(0.0, reset - time.time())
        return

    wait = _retry_after(response)
    bucket.blocked_until = time.monotonic() + wait
    logger.warning("PRC rate limited bucket %s, holding for %.1fs", name, wait)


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
    _snapshot.delete(str(guild_id))


def forget_snapshot(guild_id: str) -> None:
    _snapshot.delete(str(guild_id))


async def request(
    method: str,
    endpoint: str,
    guild_id: str,
    *,
    data: dict | None = None,
    params: dict | None = None,
    key: str | None = None,
    bucket: str = "server",
) -> tuple[int, dict]:
    """One ER:LC call.

    A 429 is never retried inline. The API docs are explicit that requests sent
    during a cooldown escalate to hours long blocks, so the bucket is parked and
    the caller gets the 429 to handle.
    """
    internal_key = key or await server_key(guild_id)
    if not internal_key:
        return 401, {"message": "This server has no ER:LC server key configured."}

    name = f"{bucket}:{guild_id}"
    waiting = cooldown(name)
    if waiting > 0:
        return 429, {"message": RATE_LIMITED, "retry_after": round(waiting, 2)}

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

    _note_headers(name, response)

    try:
        body = (
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else {}
        )
    except ValueError:
        body = {}

    if response.status_code == 429:
        return 429, {"message": RATE_LIMITED, "retry_after": cooldown(name)}

    return response.status_code, body if isinstance(body, dict) else {"data": body}


async def snapshot(guild_id: str, *, force: bool = False) -> tuple[int, dict]:
    """The whole live server in one request, cached and shared.

    Every read accessor below reads this rather than calling its own route, so
    a panel refresh costs one request instead of one per section.
    """
    if not force:
        cached = _snapshot.get(str(guild_id))
        if cached is not None:
            return cached

    async def load() -> tuple[int, dict]:
        return await request(
            "GET", "/server", guild_id, params={flag: "true" for flag in SNAPSHOT_FLAGS}
        )

    result = await _snapshot.dedupe(str(guild_id), load)

    # A 429 is deliberately not cached: the bucket already holds the cooldown,
    # and caching it would outlive the wait it describes.
    if result[0] in (200, 401, 403, 422):
        _snapshot.set(str(guild_id), result)
    return result


async def _section(guild_id: str, key: str) -> tuple[int, list]:
    status, body = await snapshot(guild_id)
    if status != 200:
        return status, []
    value = body.get(key)
    return status, value if isinstance(value, list) else []


async def server_status(guild_id: str, key: str | None = None) -> tuple[int, dict]:
    if key:
        return await request(
            "GET", "/server", guild_id, key=key, params={flag: "true" for flag in SNAPSHOT_FLAGS}
        )
    return await snapshot(guild_id)


async def players(guild_id: str) -> tuple[int, list]:
    return await _section(guild_id, "Players")


async def queue(guild_id: str) -> tuple[int, list]:
    return await _section(guild_id, "Queue")


async def vehicles(guild_id: str) -> tuple[int, list]:
    return await _section(guild_id, "Vehicles")


async def join_logs(guild_id: str) -> tuple[int, list]:
    return await _section(guild_id, "JoinLogs")


async def kill_logs(guild_id: str) -> tuple[int, list]:
    return await _section(guild_id, "KillLogs")


async def command_logs(guild_id: str) -> tuple[int, list]:
    return await _section(guild_id, "CommandLogs")


async def mod_calls(guild_id: str) -> tuple[int, list]:
    return await _section(guild_id, "ModCalls")


async def bans(guild_id: str) -> tuple[int, dict]:
    status, body = await request("GET", BANS_URL, guild_id, bucket="bans")
    return status, body if isinstance(body, dict) else {}


async def run_command(guild_id: str, command: str) -> tuple[int, dict]:
    """Serialised per guild so the one-per-five-seconds bucket is respected.

    Callers that loop over many targets get a 429 once the queue would take
    longer than `COMMAND_MAX_WAIT`, which fails fast rather than hanging past
    the frontend's own request timeout.
    """
    guild = str(guild_id)
    lock = _command_locks.setdefault(guild, asyncio.Lock())

    try:
        await asyncio.wait_for(lock.acquire(), timeout=COMMAND_MAX_WAIT)
    except asyncio.TimeoutError:
        return 429, {"message": RATE_LIMITED, "retry_after": COMMAND_INTERVAL}

    try:
        gap = COMMAND_INTERVAL - (time.monotonic() - _command_last.get(guild, 0.0))
        if gap > COMMAND_MAX_WAIT:
            return 429, {"message": RATE_LIMITED, "retry_after": round(gap, 2)}
        if gap > 0:
            await asyncio.sleep(gap)

        result = await request(
            "POST", "/server/command", guild_id, data={"command": command}, bucket="command"
        )
        _command_last[guild] = time.monotonic()
    finally:
        lock.release()

    if result[0] == 200:
        # The command changed the world, so the cached snapshot is now stale.
        forget_snapshot(guild_id)

    return result


def reset_state() -> None:
    """Test hook: drop every cache and rate limit bucket."""
    _snapshot.clear()
    _keys.clear()
    _buckets.clear()
    _command_locks.clear()
    _command_last.clear()
