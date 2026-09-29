"""Guild settings access on top of the bot's `settings` collection."""

import copy
from typing import Any

from app.core import db, snowflakes
from app.core.cache import TtlCache
from app.core.util import deep_merge, dotted, jsonable

_cache: TtlCache[dict] = TtlCache(ttl=60)

# Mirrors `base_configuration` in the bot's utils/constants.py, plus the
# panel-only sections the dashboard writes (sessions, verification, overview).
BASE_CONFIGURATION: dict[str, Any] = {
    "antiping": {"enabled": False, "role": [], "bypass_role": [], "use_hierarchy": False},
    "staff_management": {
        "enabled": False,
        "role": [],
        "management_role": [],
        "admin_role": [],
        "channel": None,
        "loa_role": [],
        "ra_role": [],
        "loa_mentioned_roles": [],
        "ra_mentioned_roles": [],
    },
    "reduced_activity": {"enabled": False, "channel": None},
    "punishments": {
        "enabled": False,
        "channel": None,
        "kick_channel": None,
        "ban_channel": None,
        "bolo_channel": None,
        "staff_alert_channel": None,
        "staff_alert_roles": [],
        "bolo_complete_roles": [],
    },
    "shift_management": {
        "enabled": False,
        "role": [],
        "channel": None,
        "quota": 0,
        "nickname_prefix": "",
        "maximum_staff": 0,
        "role_quotas": [],
        "reduced_quotas": [],
    },
    "shift_waves": {
        "enabled": False,
        "channel": None,
        "length": 1_209_600,
        "announce": True,
        "direct_message": False,
    },
    "inactivity_notices": {
        "enabled": False,
        "cooldown": 604_800,
        "warning_points": 1,
        "strike_points": 2,
        "termination_points": 6,
        "warning_role": None,
        "strike_role": None,
        "termination_role": None,
        "strip_roles": True,
        "skip_leave": True,
        "channel": None,
        "direct_message": False,
    },
    "customisation": {"prefix": ">"},
    "shift_types": {"types": []},
    "game_security": {"enabled": False, "webhook_channel": None, "channel": None, "role": []},
    "game_logging": {
        "message": {"enabled": False, "channel": None},
        "sts": {"enabled": False, "channel": None},
        "priority": {"enabled": False, "channel": None},
    },
    "ERLC": {
        "player_logs": None,
        "kill_logs": None,
        "elevation_required": None,
        "rdm_mentionables": [],
        "rdm_channel": None,
        "rdm_threshold": 4,
        "rdm_window": 20,
        # Hands RDM detection to the panel's To Do queue and gates the bot's
        # own alert off, so one burst raises one incident.
        "rdm_panel_managed": False,
        # Map units between killer and victim that only a sniper could cross.
        # The default is a placeholder until a live session is measured.
        "sniper_distance": 250,
        "sniper_repeats": 2,
        # Map units a player can cross in one tick without a teleport
        # explaining it. Ordinary driving was measured at around 650, and the
        # whole map is 3121 across, so this sits well above traffic and below
        # a real jump. Calibration mode is still the way to set it properly.
        "teleport_distance": 1500,
        # Records observed movement and kill distances so the two numbers above
        # can be set from real data rather than guessed.
        "calibration": False,
        "automatic_shifts": {"enabled": False, "shift_type": None},
        "vehicle_restrictions": {"enabled": False, "cars": []},
        # Punishes a kicked player who comes straight back. `panel_managed`
        # hands the decision to the panel's To Do queue, and gates the bot's
        # own handler off so only one of us acts.
        "kick_timer": {
            "enabled": False,
            "time": 1800,
            "punishment": "ban",
            "panel_managed": False,
            "decision_seconds": 120,
        },
    },
    "sessions": {},
    "verification": {},
    "server_overview": {},
    "infractions": {"infractions": []},
    "priorities": {},
    "erm_log_channel": None,
}


async def load(guild_id: str) -> dict:
    """Stored settings merged over the defaults, so missing keys never 500."""

    async def fetch() -> dict:
        document = {}
        if db.available():
            document = await db.settings_col().find_one({"_id": int(guild_id)}) or {}
        merged = deep_merge(copy.deepcopy(BASE_CONFIGURATION), jsonable(document))
        merged["_id"] = str(guild_id)
        return merged

    cached = _cache.get(str(guild_id))
    if cached is not None:
        return cached

    value = await _cache.dedupe(str(guild_id), fetch)
    _cache.set(str(guild_id), value)
    return value


async def save(guild_id: str, patch: dict) -> None:
    if not db.available():
        raise RuntimeError("MongoDB is not configured")

    # The dashboard works in strings and the bot in integers. Settle it here so
    # stored ids have one type, whichever surface wrote them last.
    flat = dotted(snowflakes.normalise(patch))
    if not flat:
        return

    await db.settings_col().update_one({"_id": int(guild_id)}, {"$set": flat}, upsert=True)
    forget(guild_id)


def forget(guild_id: str) -> None:
    _cache.delete(str(guild_id))
