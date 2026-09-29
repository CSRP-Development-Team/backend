"""Per guild polling of the live ER:LC server.

This is the loop the panel's live features read from. It exists separately from
the bot's five minute `iterate_prc_logs` because a two minute decision timer is
meaningless if it can take five minutes to notice the thing it is timing.

One task per guild that has a live feature switched on. Each tick is a single
`prc.snapshot` call, which also warms the cache the panel's own reads use, so
the marginal cost of a watched guild is one request per tick rather than one
per section.
"""

import asyncio
import logging
import math
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from app.core import db
from app.core.events import broker
from app.core.util import integer, text
from app.services import erlc, prc, settings as settings_service, todo

logger = logging.getLogger(__name__)

# Faster while someone is looking, slower when the panel is closed but a
# feature still needs covering.
ACTIVE_TICK = 15.0
IDLE_TICK = 30.0

# How often the set of guilds worth scanning is rebuilt.
DISCOVERY_TICK = 60.0

# A rate limited or offline server backs off rather than hammering.
PENALTY_TICK = 60.0

# Kicked players are remembered for at most this long regardless of settings,
# so a stale entry cannot ban someone hours later.
MAX_WINDOW = 6 * 3600

KICK_COMMANDS = (":kick",)

# A kill is only judged against position samples taken close to it. At a 15
# second tick a car covers a lot of ground, so a stale sample says nothing
# useful about how far apart two players were.
POSITION_SKEW = 20
POSITION_SAMPLES = 6

# Beyond this many seconds between two samples, movement says nothing useful.
MAX_SAMPLE_GAP = 60

# How long a sniper hit counts toward the repeat threshold.
SNIPER_MEMORY = 600

# Commands that legitimately move somebody. A jump explained by one of these
# inside the lookback is not suspicious.
TELEPORT_COMMANDS = (":to", ":tp", ":bring", ":load", ":respawn", ":jail", ":unjail")
TELEPORT_LOOKBACK = 30

# How long a flagged player keeps flashing on the map.
FLAG_DURATION = 60

CALIBRATION_RETENTION_HOURS = 48


class GuildState:
    """What the previous tick saw, so this tick can diff against it."""

    def __init__(self) -> None:
        self.kicked: dict[str, dict] = {}
        self.last_command: int = 0
        self.last_join: int = 0
        self.last_kill: int = 0
        self.primed: bool = False
        self.positions: list[tuple[int, dict[str, tuple[float, float]]]] = []
        self.last_sample: int = 0
        self.sniper_hits: dict[str, list[int]] = {}
        self.recent_commands: list[dict] = []
        self.recent_joins: dict[str, int] = {}
        self.teams: dict[str, str] = {}
        self.recent_team_changes: dict[str, int] = {}
        self.recent_deaths: dict[str, int] = {}
        self.flags: dict[str, dict] = {}


_states: dict[str, GuildState] = {}
_tasks: dict[str, asyncio.Task] = {}
_supervisor: asyncio.Task | None = None


def state(guild_id: str) -> GuildState:
    existing = _states.get(guild_id)
    if existing is None:
        existing = GuildState()
        _states[guild_id] = existing
    return existing


def rejoin_settings(stored: dict) -> dict:
    erlc_settings = stored.get("ERLC") or {}
    timer = erlc_settings.get("kick_timer") or {}

    return {
        "enabled": timer.get("enabled") is True,
        "panel_managed": timer.get("panel_managed") is True,
        "window": max(60, min(MAX_WINDOW, integer(timer.get("time"), 1800))),
        "decision": max(15, min(600, integer(timer.get("decision_seconds"), 120))),
        "punishment": "kick" if text(timer.get("punishment")) == "kick" else "ban",
    }


def rdm_settings(stored: dict) -> dict:
    erlc_settings = stored.get("ERLC") or {}

    return {
        "enabled": erlc_settings.get("rdm_panel_managed") is True,
        "threshold": max(2, integer(erlc_settings.get("rdm_threshold"), 4)),
        "window": max(5, integer(erlc_settings.get("rdm_window"), 20)),
        "sniper_distance": max(0, integer(erlc_settings.get("sniper_distance"), 250)),
        "sniper_repeats": max(1, integer(erlc_settings.get("sniper_repeats"), 2)),
        "teleport_distance": max(0, integer(erlc_settings.get("teleport_distance"), 1500)),
        "calibration": erlc_settings.get("calibration") is True,
    }


def wanted(stored: dict, guild_id: str = "") -> bool:
    """Whether this guild has anything the scanner needs to watch.

    Staff having the panel open counts: the live map is drawn from these ticks,
    so it has to be running while somebody is looking at it.
    """
    rejoin = rejoin_settings(stored)
    if rejoin["enabled"] and rejoin["panel_managed"]:
        return True

    rdm = rdm_settings(stored)
    if rdm["enabled"] or rdm["calibration"]:
        return True

    return bool(guild_id) and broker.listeners(guild_id) > 0


def flags_for(guild_id: str) -> dict[str, dict]:
    """Movement flags this guild currently holds, if it is being scanned."""
    guild = _states.get(str(guild_id))
    if guild is None:
        return {}

    moment = int(time.time())
    return {
        user_id: value
        for user_id, value in guild.flags.items()
        if value["until"] > moment
    }


def scanning(guild_id: str) -> bool:
    return str(guild_id) in _tasks


def _targets(command: str) -> list[str]:
    """The players named by a `:kick a,b,c` command."""
    parts = command.split(None, 1)
    if len(parts) < 2:
        return []
    return [entry.strip().lower() for entry in parts[1].split(",") if entry.strip()]


def note_kicks(guild: GuildState, rows: list[dict], window: int) -> None:
    latest = guild.last_command

    for entry in rows:
        stamp = integer(entry.get("Timestamp"))
        if stamp <= guild.last_command:
            continue

        latest = max(latest, stamp)

        command = text(entry.get("Command")).lower()
        if not command.startswith(KICK_COMMANDS):
            continue

        # Unlike the bot, commands sent through the API count. Staff kicking
        # from the panel is the common case here, and it arrives as
        # "Remote Server".
        for target in _targets(command):
            guild.kicked[target] = {"at": stamp}

    guild.last_command = latest

    cutoff = int(time.time()) - window
    for name in [key for key, value in guild.kicked.items() if value["at"] < cutoff]:
        guild.kicked.pop(name, None)


async def note_rejoins(guild_id: str, guild: GuildState, rows: list[dict], config: dict) -> int:
    latest = guild.last_join
    raised = 0

    for entry in sorted(rows, key=lambda row: integer(row.get("Timestamp"))):
        stamp = integer(entry.get("Timestamp"))
        if stamp <= guild.last_join:
            continue

        latest = max(latest, stamp)

        if entry.get("Join") is not True:
            continue

        name, user_id = erlc.split_player(entry.get("Player"))
        record = guild.kicked.get(name.lower())
        if not record:
            continue

        if not record["at"] < stamp <= record["at"] + config["window"]:
            continue

        guild.kicked.pop(name.lower(), None)

        item = await todo.raise_item(
            guild_id,
            "rejoin",
            subject={"roblox_id": user_id, "name": name},
            detail=f"Rejoined {stamp - record['at']}s after being kicked.",
            payload={"kicked_at": record["at"], "rejoined_at": stamp},
            actions=["dismiss", config["punishment"]],
            dedupe=f"rejoin:{user_id}:{record['at']}",
            deadline_seconds=config["decision"],
            default_action=config["punishment"],
        )
        if item is not None:
            await todo.announce(item)
            raised += 1

    guild.last_join = latest
    return raised


# --- positions and distance -------------------------------------------------


def sample_positions(guild: GuildState, rows: list[dict], moment: int) -> dict[str, float]:
    """Record where everyone is, returning how far each player moved.

    Distances are in map units, where the official 3121 pixel map spans the
    whole world and 0,0 is its centre, and are scaled to one standard tick.
    Ticks are not evenly spaced: an idle guild runs slower and a rate limit or
    a slow response stretches the gap further. Without scaling, a longer gap
    makes ordinary driving look like a teleport.

    An implausibly long gap returns nothing at all, because scaling cannot
    recover what happened in between.
    """
    current: dict[str, tuple[float, float]] = {}

    for entry in rows:
        parsed = erlc.player_entry(entry)
        location = parsed.get("Location")
        if not location or not parsed["ID"]:
            continue
        current[parsed["ID"]] = (location["X"], location["Z"])

    moved: dict[str, float] = {}
    elapsed = moment - guild.last_sample if guild.last_sample else 0

    if guild.positions and 0 < elapsed <= MAX_SAMPLE_GAP:
        _, previous = guild.positions[-1]
        scale = ACTIVE_TICK / elapsed

        for user_id, (x, z) in current.items():
            before = previous.get(user_id)
            if before is None:
                continue
            moved[user_id] = math.hypot(x - before[0], z - before[1]) * scale

    guild.positions.append((moment, current))
    del guild.positions[:-POSITION_SAMPLES]
    guild.last_sample = moment

    return moved


def nearest_sample(guild: GuildState, moment: int) -> dict[str, tuple[float, float]] | None:
    """The position sample closest to `moment`, if one is close enough."""
    best = None
    # Anything further than the skew from the kill is not evidence of anything.
    gap = POSITION_SKEW

    for stamp, sample in guild.positions:
        distance = abs(stamp - moment)
        # `<=` so that when two samples are equally close, which happens when
        # several ticks land in the same second, the fresher one wins.
        if distance <= gap:
            gap, best = distance, sample

    return best


def kill_distance(guild: GuildState, killer: str, killed: str, moment: int) -> float | None:
    """How far apart two players were, or None if we cannot say."""
    sample = nearest_sample(guild, moment)
    if not sample:
        return None

    first, second = sample.get(killer), sample.get(killed)
    if not first or not second:
        return None

    return math.hypot(first[0] - second[0], first[1] - second[1])


# --- kills ------------------------------------------------------------------


def fresh_kills(guild: GuildState, rows: list[dict]) -> list[dict]:
    """Kills newer than the last tick, self kills dropped."""
    latest = guild.last_kill
    kills = []

    for entry in rows:
        stamp = integer(entry.get("Timestamp"))
        if stamp <= guild.last_kill:
            continue

        latest = max(latest, stamp)

        killer_name, killer_id = erlc.split_player(entry.get("Killer"))
        killed_name, killed_id = erlc.split_player(entry.get("Killed"))

        if not killer_id or killer_id == killed_id:
            continue

        kills.append(
            {
                "killer_id": killer_id,
                "killer": killer_name,
                "killed_id": killed_id,
                "killed": killed_name,
                "at": stamp,
            }
        )

    guild.last_kill = latest
    return sorted(kills, key=lambda kill: kill["at"])


def bursts(kills: list[dict], threshold: int, window: int) -> list[list[dict]]:
    """Runs of `threshold` kills by one player inside `window` seconds."""
    by_killer: dict[str, list[dict]] = defaultdict(list)
    for kill in kills:
        by_killer[kill["killer_id"]].append(kill)

    found = []
    for entries in by_killer.values():
        index = 0
        while index < len(entries):
            first = entries[index]
            run = [kill for kill in entries[index:] if kill["at"] - first["at"] <= window]

            if len(run) >= threshold:
                found.append(run)
                index += len(run)
            else:
                index += 1

    return found


async def note_rdm(guild_id: str, guild: GuildState, kills: list[dict], config: dict) -> int:
    raised = 0

    for run in bursts(kills, config["threshold"], config["window"]):
        first = run[0]
        victims = [
            {"id": kill["killed_id"], "name": kill["killed"], "at": kill["at"]} for kill in run
        ]

        item = await todo.raise_item(
            guild_id,
            "rdm",
            subject={"roblox_id": first["killer_id"], "name": first["killer"]},
            detail=f"{len(run)} kills in {run[-1]['at'] - first['at']}s.",
            payload={"victims": victims, "window": config["window"]},
            actions=["dismiss", "kick", "ban"],
            dedupe=f"rdm:{first['killer_id']}:{first['at']}",
        )
        if item is not None:
            await todo.announce(item)
            raised += 1

    return raised


async def note_snipers(guild_id: str, guild: GuildState, kills: list[dict], config: dict) -> int:
    """Kills from further away than any normal weapon reaches.

    One long shot is not evidence, so a killer has to do it repeatedly before
    an incident is raised. Kills we have no usable position sample for are
    skipped rather than guessed at.
    """
    if not config["sniper_distance"]:
        return 0

    raised = 0

    for kill in kills:
        distance = kill_distance(guild, kill["killer_id"], kill["killed_id"], kill["at"])
        if distance is None or distance <= config["sniper_distance"]:
            continue

        hits = [
            stamp
            for stamp in guild.sniper_hits.get(kill["killer_id"], [])
            if kill["at"] - stamp <= SNIPER_MEMORY
        ]
        hits.append(kill["at"])
        guild.sniper_hits[kill["killer_id"]] = hits

        if len(hits) < config["sniper_repeats"]:
            continue

        item = await todo.raise_item(
            guild_id,
            "sniper_rdm",
            subject={"roblox_id": kill["killer_id"], "name": kill["killer"]},
            detail=f"{len(hits)} long range kills, the last from {int(distance)} map units.",
            payload={
                "victims": [{"id": kill["killed_id"], "name": kill["killed"], "at": kill["at"]}],
                "distance": int(distance),
                "threshold": config["sniper_distance"],
            },
            actions=["dismiss", "kick", "ban"],
            dedupe=f"sniper:{kill['killer_id']}:{hits[0]}",
        )
        if item is not None:
            await todo.announce(item)
            raised += 1

    return raised


# --- suspicious movement ----------------------------------------------------


def remember_commands(guild: GuildState, rows: list[dict], moment: int) -> None:
    """Keep a short window of commands so a jump can be explained."""
    for entry in rows:
        command = text(entry.get("Command")).lower()
        if not command.startswith(TELEPORT_COMMANDS):
            continue

        issuer, issuer_id = erlc.split_player(entry.get("Player"))
        guild.recent_commands.append(
            {
                "at": integer(entry.get("Timestamp")),
                "command": command,
                "issuer": issuer.lower(),
                "issuer_id": issuer_id,
            }
        )

    cutoff = moment - TELEPORT_LOOKBACK
    guild.recent_commands = [
        entry for entry in guild.recent_commands if entry["at"] >= cutoff
    ][-200:]


def remember_joins(guild: GuildState, rows: list[dict], moment: int) -> None:
    """A player who just spawned in has not teleported anywhere."""
    for entry in rows:
        if entry.get("Join") is not True:
            continue
        _, user_id = erlc.split_player(entry.get("Player"))
        if user_id:
            guild.recent_joins[user_id] = integer(entry.get("Timestamp"))

    cutoff = moment - TELEPORT_LOOKBACK
    guild.recent_joins = {
        user_id: stamp for user_id, stamp in guild.recent_joins.items() if stamp >= cutoff
    }


def remember_deaths(guild: GuildState, rows: list[dict], moment: int) -> None:
    """A player who was killed respawns, often nowhere near where they died."""
    for entry in rows:
        _, user_id = erlc.split_player(entry.get("Killed"))
        if user_id:
            guild.recent_deaths[user_id] = max(
                guild.recent_deaths.get(user_id, 0), integer(entry.get("Timestamp"))
            )

    cutoff = moment - TELEPORT_LOOKBACK
    guild.recent_deaths = {
        user_id: stamp for user_id, stamp in guild.recent_deaths.items() if stamp >= cutoff
    }


def remember_teams(guild: GuildState, players: list[dict], moment: int) -> None:
    """Note who changed team, since that respawns them at the new team's spawn.

    A spawn can be across the map, so a team change is as good a reason for a
    long jump as a join or a teleport. Only a change against a team already
    seen counts, so the first scan of somebody records them without flagging.
    """
    for entry in players:
        parsed = erlc.player_entry(entry)
        user_id = parsed["ID"]
        if not user_id:
            continue

        team = parsed["Team"]
        previous = guild.teams.get(user_id)
        if previous is not None and previous != team:
            guild.recent_team_changes[user_id] = moment
        guild.teams[user_id] = team

    present = {erlc.player_entry(entry)["ID"] for entry in players}
    guild.teams = {user_id: team for user_id, team in guild.teams.items() if user_id in present}

    cutoff = moment - TELEPORT_LOOKBACK
    guild.recent_team_changes = {
        user_id: stamp for user_id, stamp in guild.recent_team_changes.items() if stamp >= cutoff
    }


def explained(guild: GuildState, name: str, user_id: str, moment: int) -> bool:
    """Whether something in the last window accounts for a player moving far.

    A command counts if this player ran it or if they are named in it, which is
    what `:to them` and `:bring them` look like from the log's point of view.
    """
    if moment - guild.recent_joins.get(user_id, 0) <= TELEPORT_LOOKBACK:
        return True
    if moment - guild.recent_team_changes.get(user_id, 0) <= TELEPORT_LOOKBACK:
        return True
    if moment - guild.recent_deaths.get(user_id, 0) <= TELEPORT_LOOKBACK:
        return True

    lowered = name.lower()
    for entry in guild.recent_commands:
        if moment - entry["at"] > TELEPORT_LOOKBACK:
            continue
        if entry["issuer"] == lowered or entry["issuer_id"] == user_id:
            return True
        if lowered and lowered in entry["command"]:
            return True

    return False


def flag_movement(
    guild: GuildState,
    players: list[dict],
    distances: dict[str, float],
    threshold: int,
    moment: int,
) -> None:
    """Mark players whose jump nothing explains, and expire old marks."""
    if threshold <= 0:
        return

    for entry in players:
        parsed = erlc.player_entry(entry)
        user_id = parsed["ID"]
        moved = distances.get(user_id)

        if moved is None or moved <= threshold:
            continue
        if explained(guild, parsed["Name"], user_id, moment):
            continue

        guild.flags[user_id] = {
            "until": moment + FLAG_DURATION,
            "moved": int(moved),
            "reason": (
                f"Covered {int(moved)} map units in {int(ACTIVE_TICK)}s "
                "with no teleport command, team change, death or join to explain it."
            ),
        }

    for user_id in [key for key, value in guild.flags.items() if value["until"] <= moment]:
        guild.flags.pop(user_id, None)


# --- calibration ------------------------------------------------------------


async def record_calibration(guild_id: str, kind: str, values: list[float]) -> None:
    """Store observed distances so the thresholds can be set from real data."""
    if not values or not db.available():
        return

    expires = datetime.now(timezone.utc) + timedelta(hours=CALIBRATION_RETENTION_HOURS)
    stamp = int(time.time())

    await db.calibration_col().insert_many(
        [
            {
                "guild_id": str(guild_id),
                "kind": kind,
                "value": round(float(value), 2),
                "at": stamp,
                "expires_at": expires,
            }
            for value in values
        ]
    )


async def tick(guild_id: str) -> float:
    """One pass. Returns how long to wait before the next one."""
    stored = await settings_service.load(guild_id)
    if not wanted(stored, guild_id):
        return DISCOVERY_TICK

    status, body = await prc.snapshot(guild_id, force=True)
    if status != 200:
        # 429 already parked the bucket in prc; anything else means offline or
        # unconfigured, and neither is worth retrying hard.
        return PENALTY_TICK

    guild = state(guild_id)
    rejoin = rejoin_settings(stored)
    rdm = rdm_settings(stored)
    moment = int(time.time())

    commands = erlc.rows(body, "CommandLogs")
    joins = erlc.rows(body, "JoinLogs")
    kills = erlc.rows(body, "KillLogs")

    players = erlc.rows(body, "Players")
    moved = sample_positions(guild, players, moment)

    remember_commands(guild, commands, moment)
    remember_joins(guild, joins, moment)
    remember_teams(guild, players, moment)
    remember_deaths(guild, kills, moment)

    if not guild.primed:
        # First pass only records where the logs are. Without this every kick,
        # join and kill already in the buffer would be replayed as if it just
        # happened, which on startup means punishing people twice.
        guild.last_command = max([integer(entry.get("Timestamp")) for entry in commands] or [0])
        guild.last_join = max([integer(entry.get("Timestamp")) for entry in joins] or [0])
        guild.last_kill = max([integer(entry.get("Timestamp")) for entry in kills] or [0])
        guild.primed = True
        return ACTIVE_TICK if broker.listeners(guild_id) else IDLE_TICK

    if rejoin["enabled"] and rejoin["panel_managed"]:
        note_kicks(guild, commands, rejoin["window"])
        await note_rejoins(guild_id, guild, joins, rejoin)

    flag_movement(guild, players, moved, rdm["teleport_distance"], moment)

    fresh = fresh_kills(guild, kills)

    if rdm["enabled"] and fresh:
        await note_rdm(guild_id, guild, fresh, rdm)
        await note_snipers(guild_id, guild, fresh, rdm)

    if rdm["calibration"]:
        await record_calibration(guild_id, "movement", list(moved.values()))
        await record_calibration(
            guild_id,
            "kill_distance",
            [
                distance
                for kill in fresh
                if (
                    distance := kill_distance(
                        guild, kill["killer_id"], kill["killed_id"], kill["at"]
                    )
                )
                is not None
            ],
        )

    return ACTIVE_TICK if broker.listeners(guild_id) else IDLE_TICK


async def _loop(guild_id: str) -> None:
    while True:
        try:
            wait = await tick(guild_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("scanner tick failed for guild %s", guild_id)
            wait = PENALTY_TICK

        await asyncio.sleep(wait)


async def discover() -> set[str]:
    """Guilds with both a server key and a live feature switched on."""
    if not db.available():
        return set()

    keyed = await db.server_keys_col().find({}, {"_id": 1}).to_list(length=5000)
    found = set()

    for document in keyed:
        guild_id = str(document.get("_id"))
        stored = await settings_service.load(guild_id)
        if wanted(stored, guild_id):
            found.add(guild_id)

    return found


async def ensure(guild_id: str) -> bool:
    """Start scanning this guild now rather than waiting for discovery.

    Called when staff open something that reads live positions, so the map is
    not blank for up to a minute after the panel loads.
    """
    guild_id = str(guild_id)
    if guild_id in _tasks:
        return True

    if not await prc.server_key(guild_id):
        return False

    stored = await settings_service.load(guild_id)
    if not wanted(stored, guild_id):
        return False

    _tasks[guild_id] = asyncio.ensure_future(_loop(guild_id))
    logger.info("scanner started on demand for guild %s", guild_id)
    return True


def _sync(found: set[str]) -> None:
    for guild_id in found - set(_tasks):
        _tasks[guild_id] = asyncio.ensure_future(_loop(guild_id))
        logger.info("scanner started for guild %s", guild_id)

    for guild_id in set(_tasks) - found:
        _tasks.pop(guild_id).cancel()
        _states.pop(guild_id, None)
        logger.info("scanner stopped for guild %s", guild_id)


async def _supervise() -> None:
    while True:
        try:
            _sync(await discover())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("scanner discovery failed")

        await asyncio.sleep(DISCOVERY_TICK)


def start() -> None:
    global _supervisor
    if _supervisor is not None and not _supervisor.done():
        return
    _supervisor = asyncio.ensure_future(_supervise())


async def stop() -> None:
    global _supervisor
    if _supervisor is not None:
        _supervisor.cancel()
        try:
            await _supervisor
        except (asyncio.CancelledError, Exception):
            pass
        _supervisor = None

    for guild_id in list(_tasks):
        _tasks.pop(guild_id).cancel()
    _states.clear()


def reset_state() -> None:
    """Test hook."""
    _states.clear()
    for guild_id in list(_tasks):
        _tasks.pop(guild_id).cancel()
