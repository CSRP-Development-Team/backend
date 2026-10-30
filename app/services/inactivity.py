"""Inactivity points: quota discipline that accumulates across shift waves.

Missing quota in a wave earns one point. Points are the only unit stored; the
tier a member sits at (warning, strike, termination) is derived from how many
unvoided points they hold, against thresholds the guild configures. Deriving it
rather than storing it means voiding a single point walks somebody back down the
ladder for free, which is what makes the whole thing reversible.

A member can only earn one point per cooldown window, a week by default, so a
run of short waves cannot terminate somebody in a day.

Members on approved leave are skipped, since their quota was already waived.

Termination can be left to management. With automatic termination off, a
member who reaches the threshold stays at strike and is flagged as eligible,
and is only terminated when somebody does it from the ledger. Either way a
termination is recorded, so the ledger can show who has been terminated.
"""

import asyncio
import logging
from typing import Any

from app.core import db, permissions
from app.core.util import integer, new_id, now, text
from app.services import discord, quota as quota_service, settings as settings_service

logger = logging.getLogger(__name__)

TIERS = ("warning", "strike", "termination")
DEFAULT_COOLDOWN = 604_800
MAX_ADDED = 10
MAX_REASON = 300


def _config(stored: dict) -> dict:
    """Thresholds and roles, guarded so they always ascend."""
    raw = stored.get("inactivity_notices") or {}

    warning = max(1, integer(raw.get("warning_points"), 1))
    strike = max(warning + 1, integer(raw.get("strike_points"), 2))
    termination = max(strike + 1, integer(raw.get("termination_points"), 6))

    return {
        "enabled": raw.get("enabled") is True,
        "cooldown": max(0, integer(raw.get("cooldown"), DEFAULT_COOLDOWN)),
        "warning_points": warning,
        "strike_points": strike,
        "termination_points": termination,
        "warning_role": raw.get("warning_role"),
        "strike_role": raw.get("strike_role"),
        "termination_role": raw.get("termination_role"),
        "strip_roles": raw.get("strip_roles") is True,
        "auto_terminate": raw.get("auto_terminate") is not False,
        "staff_roles": [str(role) for role in raw.get("staff_roles") or [] if role],
        "skip_leave": raw.get("skip_leave") is not False,
        "channel": raw.get("channel"),
        "direct_message": raw.get("direct_message") is True,
    }


def tier_for(points: int, config: dict) -> str:
    """The highest tier this many points reaches, or an empty string."""
    if points >= config["termination_points"]:
        return "termination"
    if points >= config["strike_points"]:
        return "strike"
    if points >= config["warning_points"]:
        return "warning"
    return ""


def effective_tier(tier: str, config: dict) -> str:
    """The tier actually applied, which stops at strike without auto termination."""
    if tier == "termination" and not config["auto_terminate"]:
        return "strike"
    return tier


def _role_for(tier: str, config: dict) -> Any:
    return config.get(f"{tier}_role") if tier else None


def serialise(document: dict) -> dict:
    return {
        "id": str(document.get("_id", "")),
        "user_id": str(document.get("user_id", "")),
        "username": text(document.get("username")),
        "wave_id": str(document.get("wave_id", "")),
        "wave_number": integer(document.get("wave_number")),
        "awarded_at": integer(document.get("awarded_at")),
        "seconds": integer(document.get("seconds")),
        "quota": integer(document.get("quota")),
        "reason": text(document.get("reason")),
        "voided": document.get("voided") is True,
        "voided_by_username": text(document.get("voided_by_username")),
        "voided_at": integer(document.get("voided_at")),
        "added_by_username": text(document.get("added_by_username")),
    }


async def _points_for(guild_id: str, user_id: str = "") -> list[dict]:
    if not db.available():
        return []

    query: dict = {"guild_id": str(guild_id)}
    if user_id:
        query["user_id"] = str(user_id)

    cursor = db.activity_points_col().find(query).sort("awarded_at", -1)
    return await cursor.to_list(length=None)


async def _active_count(guild_id: str, user_id: str) -> int:
    if not db.available():
        return 0
    return await db.activity_points_col().count_documents(
        {"guild_id": str(guild_id), "user_id": str(user_id), "voided": {"$ne": True}}
    )


def may_terminate(actor_level: int, target_level: int) -> str:
    """Why this person may not terminate that one, or an empty string if they may.

    Nobody terminates management. Only management terminates an admin, and it
    takes an admin or above to terminate anybody else, so nobody can terminate
    somebody at their own level or above.
    """
    if target_level >= permissions.MANAGEMENT:
        return "Members with a management role cannot be terminated."
    if target_level >= permissions.ADMINISTRATOR and actor_level < permissions.MANAGEMENT:
        return "Only management can terminate an admin."
    if actor_level < permissions.ADMINISTRATOR:
        return "Only admins and management can terminate members."
    return ""


def may_reinstate(actor_level: int, target_level: int) -> str:
    """Why this person may not reinstate that one, or an empty string if they may.

    Restoring an admin or a manager hands their roles back, so it takes
    management. Unlike termination, management can reinstate management,
    since an automatic termination can reach them.
    """
    if target_level >= permissions.ADMINISTRATOR and actor_level < permissions.MANAGEMENT:
        return "Only management can reinstate an admin or a manager."
    if actor_level < permissions.ADMINISTRATOR:
        return "Only admins and management can reinstate members."
    return ""


def _staff_role_ids(stored: dict) -> set[str]:
    shift_settings = stored.get("shift_management") or {}
    staff_settings = stored.get("staff_management") or {}

    roles = {str(entry) for entry in shift_settings.get("role") or []}
    roles |= {str(entry) for entry in staff_settings.get("role") or []}
    return roles


async def _roster(guild_id: str, stored: dict, holders: list[str]) -> dict[str, dict]:
    """Current staff with their profiles, from the bot's own member cache.

    Asking the bot is a fraction of a second. Paging the whole guild over the
    Discord API for the same few dozen people is tens of seconds, and looking
    each profile up again afterwards is what left the ledger drawing default
    pictures until the lookups caught up. An empty roster is survivable: the
    ledger falls back to the people holding points.
    """
    from app.services import botipc

    found = await botipc.member_profiles(
        guild_id, role_ids=sorted(_staff_role_ids(stored)), user_ids=holders
    )
    return found or {}


async def ledger(guild_id: str, actor_level: int = 0) -> list[dict]:
    """Every current staff member, worst first, with their tier.

    Staff holding no points are included as clear, so the ledger shows who is
    in good standing as well as who is not. Anybody holding points who is no
    longer staff stays on it, since their history still matters.
    """
    stored = await settings_service.load(guild_id)
    config = _config(stored)

    grouped: dict[str, dict] = {}
    for document in await _points_for(guild_id):
        user_id = str(document.get("user_id", ""))
        if not user_id:
            continue

        entry = grouped.setdefault(
            user_id,
            {"user_id": user_id, "username": text(document.get("username")), "points": 0, "history": []},
        )
        entry["history"].append(serialise(document))
        if document.get("voided") is not True:
            entry["points"] += 1
        if not entry["username"]:
            entry["username"] = text(document.get("username"))

    terminated: dict[str, dict] = {}
    if db.available():
        cursor = db.inactivity_terminations_col().find({"guild_id": str(guild_id)})
        async for record in cursor:
            terminated[str(record.get("user_id"))] = record

    roster = await _roster(guild_id, stored, sorted(set(grouped) | set(terminated)))
    staff = _staff_role_ids(stored)

    # Somebody given back a role their termination took off has been
    # reinstated by hand in Discord. Tier roles do not count, since holding the
    # strike role again says nothing about being staff again. A termination
    # that removed nothing leaves nothing to notice, so those wait for the
    # Reinstate button.
    tier_roles = {str(config[f"{tier}_role"]) for tier in TIERS if config.get(f"{tier}_role")}
    for user_id, record in list(terminated.items()):
        member = roster.get(user_id)
        restorable = {str(role) for role in record.get("removed_roles") or []} - tier_roles
        if member and restorable & set(member.get("roles") or []):
            await db.inactivity_terminations_col().delete_one({"_id": record["_id"]})
            del terminated[user_id]
            logger.info("member %s in guild %s was reinstated by hand", user_id, guild_id)

    for user_id, member in roster.items():
        if not staff & set(member.get("roles") or []):
            continue
        grouped.setdefault(
            user_id,
            {
                "user_id": user_id,
                "username": member.get("global_name") or member.get("username") or "",
                "points": 0,
                "history": [],
            },
        )

    # A terminated member has usually lost the roles that put them on the
    # roster, and may hold no points, so they are kept on it explicitly.
    for user_id, record in terminated.items():
        member = roster.get(user_id) or {}
        grouped.setdefault(
            user_id,
            {
                "user_id": user_id,
                "username": text(record.get("username"))
                or member.get("global_name")
                or member.get("username")
                or "",
                "points": 0,
                "history": [],
            },
        )

    async def level_of(user_id: str) -> int:
        member = roster.get(user_id)
        return await permissions.level_from_roles(guild_id, user_id, member.get("roles")) if member else 0

    levels = dict(zip(grouped, await asyncio.gather(*(level_of(user_id) for user_id in grouped))))

    rows = []
    for entry in grouped.values():
        raw = tier_for(entry["points"], config)
        record = terminated.get(entry["user_id"])
        member = roster.get(entry["user_id"]) or {}
        target_level = levels[entry["user_id"]]
        refusal = may_terminate(actor_level, target_level)
        # Records made before the level was stored fall back to the member's
        # current level, the same way the reinstate action itself does.
        recorded_level = (record or {}).get("level")
        reinstate_refusal = (
            may_reinstate(
                actor_level,
                integer(recorded_level) if recorded_level is not None else target_level,
            )
            if record
            else ""
        )
        rows.append(
            {
                **entry,
                "handle": member.get("username") or "",
                "can_terminate": not refusal,
                "protected_reason": refusal,
                "avatar_url": member.get("avatar_url") or "",
                "tier": effective_tier(raw, config),
                "eligible": raw == "termination" and not config["auto_terminate"] and not record,
                "terminated": bool(record),
                "terminated_at": integer((record or {}).get("terminated_at")),
                "terminated_by_username": text((record or {}).get("terminated_by_username")),
                "terminated_manually": (record or {}).get("manual") is True,
                "can_reinstate": bool(record) and not reinstate_refusal,
                "reinstate_reason": reinstate_refusal,
            }
        )

    rows.sort(key=lambda entry: (-entry["points"], (entry.get("handle") or entry["username"]).lower()))
    return rows


async def _on_leave(guild_id: str) -> set[str]:
    """Members whose quota is waived by approved leave that is still running.

    The panel writes these documents capitalised and the bot writes them in
    lower case, so both shapes are read. Matching only one silently excused
    nobody who filed through the other.
    """
    if not db.available():
        return set()

    guild = int(guild_id)
    moment = now()
    excused: set[str] = set()

    cursor = db.loas_col().find({"$or": [{"Guild": guild}, {"guild_id": guild}]})
    async for entry in cursor:
        accepted = (
            entry.get("Accepted") is True
            or entry.get("accepted") is True
            or entry.get("Status") == "accepted"
        )
        if not accepted:
            continue
        if entry.get("denied") is True or entry.get("voided") is True:
            continue

        expiry = integer(
            entry.get("Expiry") or entry.get("EndEpoch") or entry.get("expiry")
        )
        if expiry and expiry < moment:
            continue

        user_id = entry.get("UserID") or entry.get("user_id")
        if user_id:
            excused.add(str(user_id))

    return excused


async def _shortfalls(guild_id: str, wave: dict) -> list[dict]:
    """Staff who did not meet quota in this wave, including those who did nothing.

    The wave's own rankings only cover people who logged a shift, so anyone who
    never went on duty is missing from them. They are exactly who this is for,
    so the roster is rebuilt from the guild's staff roles instead.
    """
    stored = await settings_service.load(guild_id)
    shift_settings = stored.get("shift_management") or {}
    staff_settings = stored.get("staff_management") or {}

    staff_role_ids = {str(entry) for entry in shift_settings.get("role") or []}
    staff_role_ids |= {str(entry) for entry in staff_settings.get("role") or []}
    if not staff_role_ids:
        return []

    worked = {
        str(entry.get("user_id")): integer(entry.get("seconds"))
        for entry in wave.get("rankings") or []
    }
    config = _config(stored)
    excused = await _on_leave(guild_id) if config["skip_leave"] else set()

    shortfalls = []
    for member in await discord.list_members(guild_id):
        user = member.get("user") or {}
        user_id = str(user.get("id", ""))
        if not user_id or user.get("bot"):
            continue

        member_roles = {str(entry) for entry in member.get("roles") or []}
        if not member_roles & staff_role_ids:
            continue
        if user_id in excused:
            continue

        quota = quota_service.resolve(shift_settings, member_roles)
        if quota <= 0:
            continue

        seconds = worked.get(user_id, 0)
        if seconds >= quota:
            continue

        shortfalls.append(
            {
                "user_id": user_id,
                "username": user.get("global_name") or user.get("username") or "Unknown member",
                "seconds": seconds,
                "quota": quota,
            }
        )

    return shortfalls


async def award(guild_id: str, wave: dict) -> list[dict]:
    """Give a point to everyone who missed quota in a closed wave.

    Returns the notices raised, each carrying the tier the member has now
    reached, so the caller can hand them to the bot.
    """
    if not db.available():
        return []

    stored = await settings_service.load(guild_id)
    config = _config(stored)
    if not config["enabled"]:
        return []

    cutoff = now() - config["cooldown"] if config["cooldown"] else 0
    notices = []

    for entry in await _shortfalls(guild_id, wave):
        user_id = entry["user_id"]

        if cutoff:
            recent = await db.activity_points_col().find_one(
                {
                    "guild_id": str(guild_id),
                    "user_id": user_id,
                    "voided": {"$ne": True},
                    "awarded_at": {"$gte": cutoff},
                }
            )
            if recent:
                continue

        before = await _active_count(guild_id, user_id)

        document = {
            "_id": new_id(),
            "guild_id": str(guild_id),
            "user_id": user_id,
            "username": entry["username"],
            "wave_id": str(wave.get("_id", "")),
            "wave_number": integer(wave.get("number")),
            "awarded_at": now(),
            "seconds": entry["seconds"],
            "quota": entry["quota"],
            "voided": False,
        }
        await db.activity_points_col().insert_one(document)

        after = before + 1
        raw_previous = tier_for(before, config)
        raw = tier_for(after, config)
        previous_tier = effective_tier(raw_previous, config)
        tier = effective_tier(raw, config)

        # Reaching the threshold with auto termination off changes nothing in
        # Discord, but management needs to hear about it, so it still counts as
        # a change worth announcing.
        eligible = raw == "termination" and not config["auto_terminate"]
        newly_eligible = eligible and raw_previous != "termination"
        changed = tier != previous_tier or newly_eligible

        if tier == "termination" and changed:
            await _record_termination(
                guild_id,
                user_id,
                entry["username"],
                after,
                manual=False,
                level=await permissions.level_for(guild_id, user_id),
            )

        notices.append(
            {
                **serialise(document),
                "points": after,
                "tier": tier,
                "tier_changed": changed,
                "eligible": newly_eligible,
            }
        )

    if notices:
        logger.info(
            "raised %s inactivity point(s) for guild %s from wave %s",
            len(notices),
            guild_id,
            wave.get("number"),
        )
        await _remember_removed(guild_id, await _notify(guild_id, config, notices))

    return notices


async def void(guild_id: str, point_id: str, voided_by: str, voided_by_username: str) -> dict | None:
    """Void one point and walk the member back down the ladder if needed."""
    if not db.available():
        return None

    document = await db.activity_points_col().find_one_and_update(
        {"_id": point_id, "guild_id": str(guild_id), "voided": {"$ne": True}},
        {
            "$set": {
                "voided": True,
                "voided_by": str(voided_by),
                "voided_by_username": voided_by_username,
                "voided_at": now(),
            }
        },
        return_document=True,
    )
    if not document:
        return None

    stored = await settings_service.load(guild_id)
    config = _config(stored)

    user_id = str(document.get("user_id"))
    after = await _active_count(guild_id, user_id)
    tier = effective_tier(tier_for(after, config), config)

    # Voiding below the threshold undoes an automatic termination. A manual one
    # was somebody's decision rather than the ledger's, so it stays.
    if tier != "termination":
        await db.inactivity_terminations_col().delete_many(
            {"guild_id": str(guild_id), "user_id": user_id, "manual": {"$ne": True}}
        )

    notice = {
        **serialise(document),
        "points": after,
        "tier": tier,
        "tier_changed": True,
        "voided": True,
    }

    await _notify(guild_id, config, [notice], voided=True)
    return notice


async def add(
    guild_id: str,
    user_id: str,
    count: int,
    reason: str,
    by_id: str,
    by_username: str,
    actor_level: int,
) -> tuple[dict | None, str]:
    """Give a member points by hand, each carrying the reason given.

    The tier moves and is announced the same way as points from a wave. Points
    that would terminate somebody automatically are refused unless the person
    adding them could terminate that member themselves.
    """
    if not db.available():
        return None, "The ledger is unavailable right now, try again shortly."

    reason = text(reason).strip()[:MAX_REASON]
    if not reason:
        return None, "Give a reason for the points."
    if count < 1 or count > MAX_ADDED:
        return None, f"Add between 1 and {MAX_ADDED} points at a time."

    stored = await settings_service.load(guild_id)
    config = _config(stored)

    before = await _active_count(guild_id, user_id)
    after = before + count
    raw_previous = tier_for(before, config)
    raw = tier_for(after, config)
    previous_tier = effective_tier(raw_previous, config)
    tier = effective_tier(raw, config)

    permissions.forget_level(guild_id, user_id)
    target_level = await permissions.level_for(guild_id, user_id)
    if tier == "termination" and tier != previous_tier:
        refusal = may_terminate(actor_level, target_level)
        if refusal:
            return None, f"That many points would terminate them. {refusal}"

    member = await discord.get_member(str(guild_id), str(user_id))
    user = (member or {}).get("user") or {}
    if not member:
        return None, "That member is not in the server."
    username = user.get("global_name") or user.get("username") or "Unknown member"

    moment = now()
    documents = [
        {
            "_id": new_id(),
            "guild_id": str(guild_id),
            "user_id": str(user_id),
            "username": username,
            "wave_id": "",
            "wave_number": 0,
            "awarded_at": moment,
            "seconds": 0,
            "quota": 0,
            "reason": reason,
            "added_by": str(by_id),
            "added_by_username": by_username,
            "voided": False,
        }
        for _ in range(count)
    ]
    await db.activity_points_col().insert_many(documents)

    eligible = raw == "termination" and not config["auto_terminate"]
    newly_eligible = eligible and raw_previous != "termination"

    if tier == "termination" and tier != previous_tier:
        await _record_termination(guild_id, user_id, username, after, manual=False, level=target_level)

    notice = {
        **serialise(documents[0]),
        "points": after,
        "added": count,
        "tier": tier,
        "tier_changed": True,
        "eligible": newly_eligible,
    }
    await _remember_removed(guild_id, await _notify(guild_id, config, [notice]))
    return notice, ""


async def _record_termination(
    guild_id: str,
    user_id: str,
    username: str,
    points: int,
    manual: bool,
    by_id: str = "",
    by_username: str = "",
    level: int = 0,
) -> None:
    await db.inactivity_terminations_col().update_one(
        {"guild_id": str(guild_id), "user_id": str(user_id)},
        {
            "$setOnInsert": {
                "_id": new_id(),
                "guild_id": str(guild_id),
                "user_id": str(user_id),
                "username": username,
                "points": points,
                "manual": manual,
                "terminated_by": str(by_id),
                "terminated_by_username": by_username,
                "terminated_at": now(),
                "level": level,
                "removed_roles": [],
            }
        },
        upsert=True,
    )


async def _remember_removed(guild_id: str, removed: dict[str, list[str]]) -> None:
    """Keep the roles each termination actually took off, so they can go back."""
    for user_id, roles in removed.items():
        await db.inactivity_terminations_col().update_one(
            {"guild_id": str(guild_id), "user_id": str(user_id)},
            {"$set": {"removed_roles": [str(role) for role in roles]}},
        )


async def terminate(
    guild_id: str, user_id: str, by_id: str, by_username: str, actor_level: int
) -> tuple[dict | None, str]:
    """Terminate a member from the ledger, whatever their points.

    This is the same outcome as an automatic termination: the termination role
    goes on, the other tier roles and the configured staff roles come off, and
    it is announced. Returns the notice, or None and the reason it was refused.

    Who may be terminated is decided here from the target's current roles, not
    from what the ledger showed, since those can change between the two.
    """
    if not db.available():
        return None, "The ledger is unavailable right now, try again shortly."

    permissions.forget_level(guild_id, user_id)
    target_level = await permissions.level_for(guild_id, user_id)
    refusal = may_terminate(actor_level, target_level)
    if refusal:
        return None, refusal

    existing = await db.inactivity_terminations_col().find_one(
        {"guild_id": str(guild_id), "user_id": str(user_id)}
    )
    if existing:
        return None, "That member is already terminated."

    stored = await settings_service.load(guild_id)
    config = _config(stored)

    latest = await db.activity_points_col().find_one(
        {"guild_id": str(guild_id), "user_id": str(user_id)}, sort=[("awarded_at", -1)]
    )
    username = text((latest or {}).get("username"))
    if not username:
        member = await discord.get_member(str(guild_id), str(user_id))
        user = (member or {}).get("user") or {}
        username = user.get("global_name") or user.get("username") or "Unknown member"

    points = await _active_count(guild_id, user_id)
    await _record_termination(
        guild_id,
        user_id,
        username,
        points,
        manual=True,
        by_id=by_id,
        by_username=by_username,
        level=target_level,
    )

    notice = {
        "user_id": str(user_id),
        "username": username,
        "points": points,
        "tier": "termination",
        "tier_changed": True,
        "manual": True,
        "terminated_by_username": by_username,
    }
    await _remember_removed(guild_id, await _notify(guild_id, config, [notice]))
    return notice, ""


async def reinstate(
    guild_id: str, user_id: str, by_id: str, by_username: str, actor_level: int
) -> tuple[dict | None, str]:
    """Undo a termination: put back what it removed and lift the record.

    Points are kept. Whether this person may reinstate that one is judged by
    the level the member held when terminated, not by what they hold now,
    because a termination can strip every staff role and leave an admin
    looking like nobody, which would let any admin restore another admin.
    """
    if not db.available():
        return None, "The ledger is unavailable right now, try again shortly."

    record = await db.inactivity_terminations_col().find_one(
        {"guild_id": str(guild_id), "user_id": str(user_id)}
    )
    if not record:
        return None, "That member is not terminated."

    level = record.get("level")
    if level is None:
        level = await permissions.level_for(guild_id, user_id)

    refusal = may_reinstate(actor_level, integer(level))
    if refusal:
        return None, refusal

    stored = await settings_service.load(guild_id)
    config = _config(stored)

    notice = {
        "user_id": str(user_id),
        "username": text(record.get("username")) or "Unknown member",
        "points": await _active_count(guild_id, user_id),
        "tier": "",
        "tier_changed": True,
        "reinstate": True,
        "restore_roles": record.get("removed_roles") or [],
        "by_username": by_username,
    }

    await db.inactivity_terminations_col().delete_one({"_id": record["_id"]})
    await _notify(guild_id, config, [notice])
    return notice, ""


async def _notify(
    guild_id: str, config: dict, notices: list[dict], voided: bool = False
) -> dict[str, list[str]]:
    """Hand the notices to the bot so it can move roles and announce.

    Returns the roles each terminated member actually lost, as the bot reports
    them, keyed by user id.
    """
    from app.services import botipc

    payload = []
    for notice in notices:
        if not str(notice.get("user_id", "")).isdigit():
            continue

        reinstating = notice.get("reinstate") is True
        payload.append(
            {
                "user_id": int(notice["user_id"]),
                "username": notice.get("username", ""),
                "points": integer(notice.get("points")),
                "tier": notice.get("tier") or "",
                "tier_changed": notice.get("tier_changed") is True,
                "seconds": integer(notice.get("seconds")),
                "quota": integer(notice.get("quota")),
                "wave_number": integer(notice.get("wave_number")),
                "manual": notice.get("manual") is True,
                "eligible": notice.get("eligible") is True,
                "added": integer(notice.get("added")),
                "reason": text(notice.get("reason")),
                "added_by_username": text(notice.get("added_by_username")),
                "terminated_by_username": text(notice.get("terminated_by_username")),
                "reinstate": reinstating,
                "restore_roles": [str(role) for role in notice.get("restore_roles") or []],
                "by_username": text(notice.get("by_username")),
                "role": None if reinstating else _role_for(notice.get("tier") or "", config),
                "clear_roles": (
                    [config["termination_role"]] if config["termination_role"] else []
                )
                if reinstating
                else [
                    _role_for(tier, config)
                    for tier in TIERS
                    if tier != (notice.get("tier") or "") and _role_for(tier, config)
                ],
            }
        )

    if not payload:
        return {}

    status, body = await botipc.post(
        "/inactivity_notice",
        {
            "guild_id": int(guild_id),
            "voided": voided,
            "channel": config["channel"],
            "direct_message": config["direct_message"],
            "strip_roles": config["strip_roles"],
            "staff_roles": [int(role) for role in config["staff_roles"] if role.isdigit()],
            "thresholds": {
                "warning": config["warning_points"],
                "strike": config["strike_points"],
                "termination": config["termination_points"],
            },
            "notices": payload,
        },
    )
    if status != 200:
        return {}

    removed = body.get("removed") or {}
    return {str(key): list(value) for key, value in removed.items() if isinstance(value, list)}
