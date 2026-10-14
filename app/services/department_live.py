"""Departments in game: which department members are in the ER:LC server.

A member is matched to a player by the Roblox account they linked on the
dashboard, and failing that by their Discord nickname against the names in
game, the same convention `roblox.name_for_discord` follows. Rosters come from
the bot's member cache, so they are kept briefly per main server; who is on a
department shift is always read fresh.
"""

import logging

from app.core import db
from app.core.cache import TtlCache
from app.core.util import integer, text
from app.services import department_shifts as shifts
from app.services import departments
from app.services.roblox import nickname_candidates

logger = logging.getLogger(__name__)

_rosters: TtlCache[list[dict]] = TtlCache(60)


async def _links(discord_ids: list[str]) -> dict[str, str]:
    """Discord id to linked Roblox id."""
    ids = [entry for entry in discord_ids if entry.isdigit()]
    if not ids or not db.available():
        return {}
    found = {}
    async for entry in db.oauth2_col().find(
        {"discord_id": {"$in": ids + [int(entry) for entry in ids]}}, {"discord_id": 1, "roblox_id": 1}
    ):
        if entry.get("roblox_id"):
            found[str(entry.get("discord_id"))] = str(entry["roblox_id"])
    return found


def _department(document: dict) -> dict:
    return {
        "id": text(document.get("_id")),
        "name": text(document.get("name")),
        "short_name": text(document.get("short_name")),
        "colour": text(document.get("colour")),
        "team": text(document.get("team")),
    }


async def _roster(document: dict) -> list[dict]:
    """Everybody holding a rank in a department, with how to find them in game."""

    async def load() -> list[dict]:
        people = await shifts.roster(document)
        linked = await _links(list(people))
        return [
            {
                "user_id": user_id,
                "name": person["name"],
                "avatar_url": person["avatar_url"],
                "callsign": person["callsign"],
                "rank_name": person["rank_name"],
                "rank_index": person["rank_index"],
                "roblox_id": linked.get(user_id, ""),
                "names": [name.lower() for name in nickname_candidates({"nick": person["name"]})],
            }
            for user_id, person in people.items()
        ]

    return await _rosters.fetch(text(document.get("_id")), load) or []


async def _members(document: dict) -> list[dict]:
    """The roster plus anybody on a shift, each with their shift if they are on one."""
    running = {text(entry.get("user_id")): entry for entry in await shifts.all_active(text(document.get("_id")))}
    members = [dict(entry) for entry in await _roster(document)]
    known = {entry["user_id"] for entry in members}

    missing = [user_id for user_id in running if user_id not in known]
    if missing:
        people = await shifts.roster(document, missing)
        linked = await _links(missing)
        for user_id in missing:
            person = people.get(user_id) or {}
            members.append(
                {
                    "user_id": user_id,
                    "name": person.get("name") or "Unknown member",
                    "avatar_url": person.get("avatar_url") or "",
                    "callsign": person.get("callsign") or "",
                    "rank_name": person.get("rank_name") or "",
                    "rank_index": integer(person.get("rank_index")),
                    "roblox_id": linked.get(user_id, ""),
                    "names": [name.lower() for name in nickname_candidates({"nick": person.get("name") or ""})],
                }
            )

    for entry in members:
        shift = running.get(entry["user_id"])
        entry["shift"] = (
            {
                "type_name": text(shift.get("type_name")),
                "started_at": integer(shift.get("started_at")),
                "on_break": shifts.on_break(shift),
                "break_seconds": shifts.break_seconds(shift),
            }
            if shift
            else None
        )
    return members


def _match(members: list[dict], players: list[dict]) -> dict[str, dict]:
    """Discord id to the player they are in game, for every member who is."""
    by_id = {text(player.get("ID")): player for player in players if text(player.get("ID"))}
    by_name = {text(player.get("Name")).lower(): player for player in players if text(player.get("Name"))}

    found = {}
    for member in members:
        player = by_id.get(member["roblox_id"]) if member["roblox_id"] else None
        if player is None and not member["roblox_id"]:
            player = next((by_name[name] for name in member["names"] if name in by_name), None)
        if player is not None:
            found[member["user_id"]] = player
    return found


def _public(member: dict, player: dict | None) -> dict:
    return {
        "user_id": member["user_id"],
        "name": member["name"],
        "avatar_url": member["avatar_url"],
        "callsign": member["callsign"],
        "rank_name": member["rank_name"],
        "shift": member["shift"],
        "player": (
            {"id": text(player.get("ID")), "name": text(player.get("Name")), "team": text(player.get("Team"))}
            if player
            else None
        ),
    }


async def for_panel(main_guild_id: str, players: list[dict]) -> dict:
    """Every department of a main server: who is on duty, and a tag for each player in game."""
    found = []
    tags: dict[str, dict] = {}

    for document in await departments.for_server(main_guild_id):
        if not text(document.get("guild_id")):
            continue
        department = _department(document)
        members = await _members(document)
        matched = _match(members, players)

        for member in members:
            player = matched.get(member["user_id"])
            if not player:
                continue
            roblox_id = text(player.get("ID"))
            current = tags.get(roblox_id)
            if current and (current["on_duty"] or not member["shift"]):
                continue
            tags[roblox_id] = {
                "department_id": department["id"],
                "short_name": department["short_name"] or department["name"],
                "colour": department["colour"],
                "callsign": member["callsign"],
                "rank_name": member["rank_name"],
                "on_duty": bool(member["shift"]),
                "user_id": member["user_id"],
            }

        on_duty = [
            _public(member, matched.get(member["user_id"])) for member in members if member["shift"]
        ]
        on_duty.sort(key=lambda entry: entry["shift"]["started_at"])
        found.append({**department, "on_duty": on_duty, "in_game": len(matched)})

    return {"departments": found, "players": tags}


async def for_department(document: dict, players: list[dict]) -> dict:
    """A department's members in game, and the players on its team who are not members."""
    team = text(document.get("team"))
    members = await _members(document)
    matched = _match(members, players)
    member_of = {text(player.get("ID")): user_id for user_id, player in matched.items()}
    by_user = {member["user_id"]: member for member in members}

    rows = []
    for player in players:
        roblox_id = text(player.get("ID"))
        user_id = member_of.get(roblox_id)
        if not user_id and (not team or text(player.get("Team")) != team):
            continue
        member = by_user.get(user_id) if user_id else None
        rows.append({"player": player, "member": _public(member, player) if member else None})

    on_duty = [_public(member, matched.get(member["user_id"])) for member in members if member["shift"]]
    on_duty.sort(key=lambda entry: entry["shift"]["started_at"])
    return {"department": _department(document), "players": rows, "on_duty": on_duty}
