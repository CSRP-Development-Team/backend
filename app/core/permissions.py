"""Permission resolution shared by every guild scoped route.

Two systems overlap:

* The bot's role hierarchy from `settings.staff_management` gives a numeric
  level: 1 moderator, 2 administrator, 3 management. Guild owners and members
  with Discord's Administrator permission are always 3.
* An optional per-guild custom mode, stored by the panel, maps Discord roles to
  fine grained permission keys (`dashboard.<section>.view`, `panel.<action>`).
"""

from typing import Any

from app.core import db
from app.core.cache import TtlCache
from app.core.util import int_ids
from app.services import discord

MANAGEMENT = 3
ADMINISTRATOR = 2
MODERATOR = 1

# Matches the bot's own checks in erm.py: `management_check` grants on
# manage_guild and `admin_check` on administrator. discord.py elevates every
# permission for Administrator holders, so both end up at management there;
# the panel has to agree or a member could act via the bot but not the site.
DISCORD_ADMINISTRATOR = 1 << 3
DISCORD_MANAGE_GUILD = 1 << 5
ELEVATED = DISCORD_ADMINISTRATOR | DISCORD_MANAGE_GUILD

_levels: TtlCache[int] = TtlCache(ttl=30)
_custom: TtlCache[dict] = TtlCache(ttl=30)

DASHBOARD_SECTIONS: list[tuple[str, str]] = [
    ("basic", "Basic Settings"),
    ("setup", "Setup"),
    ("anti-ping", "Anti Ping"),
    ("applications", "Applications"),
    ("audit-log", "Audit Log"),
    ("game-automation", "Game Automation"),
    ("game-integration", "Game Integration"),
    ("game-logging", "Game Logging"),
    ("loa", "Leave of Absence"),
    ("mass-actions", "Mass Actions"),
    ("permissions", "Permissions"),
    ("priorities", "Priorities"),
    ("punishments", "Punishments"),
    ("reduced-activity", "Reduced Activity"),
    ("reminders", "Reminders"),
    ("security", "Security"),
    ("server-overview", "Server Overview"),
    ("sessions", "Sessions"),
    ("shift-management", "Shift Management"),
    ("shift-waves", "Shift Waves"),
    ("staff-management", "Staff Management"),
    ("verification", "Verification"),
    ("whitelabel", "Whitelabel"),
]

PANEL_ACTIONS: list[tuple[str, str, str, int]] = [
    ("panel.shift.start", "Start a shift", "Go on duty from the panel.", MODERATOR),
    ("panel.shift.end", "End a shift", "Go off duty from the panel.", MODERATOR),
    ("panel.shift.break", "Toggle a break", "Pause and resume their own shift.", MODERATOR),
    ("panel.shift.forceEnd", "End someone's shift", "Force another member off duty.", MANAGEMENT),
    ("panel.shift.void", "Void a shift", "Delete a shift without logging its time.", MANAGEMENT),
    ("panel.moderation.create", "Log a moderation", "Warn, kick, ban or BOLO a player.", MODERATOR),
    ("panel.moderation.update", "Edit a moderation", "Change the reason or type of a log.", ADMINISTRATOR),
    ("panel.moderation.delete", "Delete a moderation", "Remove a moderation log entirely.", ADMINISTRATOR),
    ("panel.moderation.complete", "Complete a BOLO", "Mark a BOLO as resolved.", ADMINISTRATOR),
    ("panel.priority.update", "Answer priorities", "Accept or deny priority requests.", MODERATOR),
    ("panel.request.ack", "Acknowledge requests", "Acknowledge a staff request.", MODERATOR),
    ("panel.request.ackAll", "Acknowledge all requests", "Clear the whole request queue.", MODERATOR),
    ("panel.assistance.request", "Request assistance", "Ask other staff for help.", MODERATOR),
    ("panel.todo.view", "See the To Do list", "Open the panel's To Do queue.", MODERATOR),
    ("panel.todo.resolve", "Answer To Do items", "Dismiss or complete a To Do item.", MODERATOR),
]

PLAYER_COMMANDS: list[tuple[str, str, int]] = [
    ("bring", "Bring a player", MODERATOR),
    ("teleport", "Teleport to a player", MODERATOR),
    ("kick", "Kick a player", MODERATOR),
    ("ban", "Ban a player", ADMINISTRATOR),
    ("jail", "Jail a player", MODERATOR),
    ("unjail", "Release a player", MODERATOR),
    ("wanted", "Mark a player wanted", MODERATOR),
    ("unwanted", "Clear wanted status", MODERATOR),
    ("heal", "Heal a player", MODERATOR),
    ("kill", "Kill a player", MODERATOR),
    ("respawn", "Respawn a player", MODERATOR),
    ("refresh", "Refresh a player", MODERATOR),
]


def view_key(section: str) -> str:
    return f"dashboard.{section}.view"


def manage_key(section: str) -> str:
    return f"dashboard.{section}.manage"


def catalogue() -> list[dict]:
    dashboard = {
        "key": "dashboard",
        "label": "Dashboard",
        "permissions": [
            entry
            for section, label in DASHBOARD_SECTIONS
            for entry in (
                {
                    "key": view_key(section),
                    "label": f"View {label}",
                    "description": f"Open the {label} page.",
                    "level": MODERATOR,
                },
                {
                    "key": manage_key(section),
                    "label": f"Manage {label}",
                    "description": f"Change anything on the {label} page.",
                    "level": ADMINISTRATOR,
                },
            )
        ],
    }

    panel_group = {
        "key": "panel",
        "label": "Moderation Panel",
        "permissions": [
            {"key": key, "label": label, "description": description, "level": level}
            for key, label, description, level in PANEL_ACTIONS
        ],
    }

    player_group = {
        "key": "panel.player",
        "label": "In-game Commands",
        "permissions": [
            {
                "key": f"panel.player.{command}",
                "label": label,
                "description": f"Run :{command} from the panel.",
                "level": level,
            }
            for command, label, level in PLAYER_COMMANDS
        ],
    }

    return [dashboard, panel_group, player_group]


def known_keys() -> set[str]:
    return {entry["key"] for group in catalogue() for entry in group["permissions"]}


async def _staff_roles(guild_id: str) -> dict[str, list[int]]:
    if not db.available():
        return {"staff": [], "admin": [], "management": []}

    document = await db.settings_col().find_one({"_id": int(guild_id)}) or {}
    staff = document.get("staff_management") or {}
    return {
        "staff": int_ids(staff.get("role")),
        "admin": int_ids(staff.get("admin_role")),
        "management": int_ids(staff.get("management_role")),
    }


async def level_from_roles(guild_id: str, user_id: str, member_roles: Any) -> int:
    """The level a member holds given their roles, without fetching the member.

    Split out of `level_for` so a caller that already has roles for many
    members, such as the ledger, does not look each of them up again.
    """
    guild = await discord.get_guild(guild_id)
    if guild and str(guild.get("owner_id", "")) == str(user_id):
        return MANAGEMENT

    held = {int(entry) for entry in member_roles or [] if str(entry).isdigit()}

    for role in await discord.get_roles(guild_id):
        if int(role.get("id", 0)) not in held:
            continue
        try:
            permissions = int(role.get("permissions", 0))
        except (TypeError, ValueError):
            permissions = 0
        if permissions & ELEVATED:
            return MANAGEMENT

    configured = await _staff_roles(guild_id)
    if held & set(configured["management"]):
        return MANAGEMENT
    if held & set(configured["admin"]):
        return ADMINISTRATOR
    if held & set(configured["staff"]):
        return MODERATOR
    return 0


async def level_for(guild_id: str, user_id: str) -> int:
    """Numeric permission level of a member in a guild, 0 when they are not staff."""

    key = f"{guild_id}:{user_id}"
    cached = _levels.get(key)
    if cached is not None:
        return cached

    async def load() -> int:
        guild = await discord.get_guild(guild_id)
        if guild and str(guild.get("owner_id", "")) == str(user_id):
            return MANAGEMENT

        member = await discord.get_member(guild_id, user_id)
        if member is None:
            return 0

        return await level_from_roles(guild_id, user_id, member.get("roles", []))

    level = await _levels.dedupe(key, load)
    _levels.set(key, level)
    return level


def set_cached_level(guild_id: str, user_id: str, level: int) -> None:
    _levels.set(f"{guild_id}:{user_id}", level)


def forget_level(guild_id: str, user_id: str) -> None:
    _levels.delete(f"{guild_id}:{user_id}")
    discord.forget_member(guild_id, user_id)


async def custom_config(guild_id: str) -> dict:
    async def load() -> dict:
        if not db.available():
            return {"mode": "default", "roles": []}
        document = await db.permissions_col().find_one({"_id": str(guild_id)})
        if not document:
            return {"mode": "default", "roles": []}
        return {
            "mode": "custom" if document.get("mode") == "custom" else "default",
            "roles": document.get("roles") or [],
        }

    cached = _custom.get(str(guild_id))
    if cached is not None:
        return cached

    value = await _custom.dedupe(str(guild_id), load)
    _custom.set(str(guild_id), value)
    return value


def forget_custom(guild_id: str) -> None:
    _custom.delete(str(guild_id))


async def resolve(guild_id: str, user_id: str) -> dict[str, Any]:
    """Everything `/{guild}/permissions/me` needs: mode, level and granted keys."""

    level = await level_for(guild_id, user_id)
    config = await custom_config(guild_id)

    granted: dict[str, bool] = {}
    if config["mode"] == "custom":
        member = await discord.get_member(guild_id, user_id)
        member_roles = {str(entry) for entry in (member or {}).get("roles", [])}
        allowed = known_keys()

        for role in config["roles"]:
            role_ids = {str(entry) for entry in role.get("discord_role_ids") or []}
            if not role_ids & member_roles:
                continue
            for key, value in (role.get("permissions") or {}).items():
                if value is True and key in allowed:
                    granted[key] = True

    return {"mode": config["mode"], "level": level, "permissions": granted}


def can_view(resolved: dict, section: str) -> bool:
    if resolved["level"] >= MANAGEMENT:
        return True
    return bool(resolved["permissions"].get(view_key(section)))


def can_manage(resolved: dict, section: str) -> bool:
    if resolved["level"] >= MANAGEMENT:
        return True
    return bool(resolved["permissions"].get(manage_key(section)))
