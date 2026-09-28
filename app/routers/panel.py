import logging

from fastapi import APIRouter, Body, Path, Query
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import Guild, Member
from app.core.events import broker
from app.core.util import integer, new_id, now, text
from app.services import botipc, discord, erlc, prc, roblox, settings as settings_service, todo
from app.services.panel_actions import end_shift, start_shift, toggle_break
from app.services import shifts as shift_service
from app.services.shifts import active_shift

logger = logging.getLogger(__name__)

router = APIRouter(tags=["panel"])

PLAYER_COMMANDS = {
    # Remote server management runs as the server, not as a person, so :bring
    # and :to have nobody to move. Name both ends explicitly instead: :tp moves
    # the first player to the second.
    "BringPlayer": ("bring", ":tp {target} {executor}", permissions.MODERATOR),
    "TeleportPlayer": ("teleport", ":tp {executor} {target}", permissions.MODERATOR),
    "KickPlayer": ("kick", ":kick {target}", permissions.MODERATOR),
    "BanPlayer": ("ban", ":ban {target}", permissions.ADMINISTRATOR),
    "JailPlayer": ("jail", ":jail {target}", permissions.MODERATOR),
    "UnjailPlayer": ("unjail", ":unjail {target}", permissions.MODERATOR),
    "WantedPlayer": ("wanted", ":wanted {target}", permissions.MODERATOR),
    "UnwantedPlayer": ("unwanted", ":unwanted {target}", permissions.MODERATOR),
    "HealPlayer": ("heal", ":heal {target}", permissions.MODERATOR),
    "KillPlayer": ("kill", ":kill {target}", permissions.MODERATOR),
    "RespawnPlayer": ("respawn", ":respawn {target}", permissions.MODERATOR),
    "RefreshPlayer": ("refresh", ":refresh {target}", permissions.MODERATOR),
}


# --- own shift --------------------------------------------------------------


@router.post("/{guild_id}/StartShift")
async def panel_start_shift(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MODERATOR, "panel.shift.start")

    existing = await active_shift(context.guild_id, context.discord_id)
    if existing:
        return JSONResponse({"message": "You are already on duty."}, status_code=409)

    stored = await settings_service.load(context.guild_id)
    allowed = {
        text(entry.get("name"))
        for entry in (stored.get("shift_types") or {}).get("types") or []
        if isinstance(entry, dict)
    } or {"Default"}

    shift_type = text(body.get("type"), "Default")
    if shift_type not in allowed:
        return JSONResponse({"message": "That shift type no longer exists."}, status_code=400)

    if not await shift_service.may_use(context.guild_id, context.discord_id, stored, shift_type):
        return JSONResponse(
            {"message": "You do not have access to this shift type."}, status_code=403
        )

    document = await start_shift(context.guild_id, context.discord_id, shift_type)
    return {"ok": True, "ID": str(document["_id"])}


@router.post("/{guild_id}/EndShift")
async def panel_end_shift(context: Guild, ID: str = Query(default="")):
    context.require(permissions.MODERATOR, "panel.shift.end")

    document = await db.shifts_col().find_one(
        {"_id": shift_service.identifier(ID), "Guild": int(context.guild_id)}
    )
    if not document:
        return JSONResponse({"message": "That shift no longer exists."}, status_code=404)
    if str(document.get("UserID")) != context.discord_id:
        context.require(permissions.MANAGEMENT, "panel.shift.forceEnd")

    ended = await end_shift(context.guild_id, ID)
    if not ended:
        return JSONResponse({"message": "That shift has already ended."}, status_code=409)

    return {"ok": True}


@router.post("/{guild_id}/ToggleBreak")
async def panel_toggle_break(context: Guild, ID: str = Query(default="")):
    context.require(permissions.MODERATOR, "panel.shift.break")

    document = await db.shifts_col().find_one(
        {"_id": shift_service.identifier(ID), "Guild": int(context.guild_id)}
    )
    if not document:
        return JSONResponse({"message": "That shift no longer exists."}, status_code=404)
    if str(document.get("UserID")) != context.discord_id:
        context.require(permissions.MANAGEMENT)

    state = await toggle_break(context.guild_id, ID)
    if state is None:
        return JSONResponse({"message": "That shift is not running."}, status_code=409)

    return {"ok": True, "state": state}


# --- priorities -------------------------------------------------------------


def _priority(document: dict) -> dict:
    return {
        "id": str(document.get("_id", "")),
        "user_id": str(document.get("user_id", "")),
        "reason": text(document.get("reason"), "No reason given"),
        "players": [str(entry) for entry in document.get("players") or []],
        "status": text(document.get("status"), "pending"),
        "created_at": integer(document.get("created_at")),
        "priority_message": text(document.get("priority_message")),
        "priority_time": integer(document.get("priority_time")),
        "comments": document.get("comments") or [],
    }


@router.get("/{guild_id}/GetActivePriorities")
async def active_priorities(context: Guild) -> dict:
    cursor = (
        db.priorities_col()
        .find({"guild_id": context.guild_id, "status": {"$ne": "expired"}})
        .sort("created_at", -1)
        .limit(50)
    )
    documents = await cursor.to_list(length=50)
    return {"priorities": [_priority(entry) for entry in documents]}


MEMBER_PRIORITY_REASON = 500
MEMBER_PRIORITY_MINUTES = 1440
MEMBER_PRIORITY_FLOOR = 60


async def _member_priority_refusal(
    context, priority_settings: dict, member: dict | None, body: dict
) -> tuple[str, int] | None:
    """Why a community member may not make this request, with its status.

    Each request posts to the priorities channel and waits on staff, so a
    member may only have one outstanding, and even with no cooldown set they
    wait a minute between requests.
    """
    if not member:
        return "You have to be in the server to request a priority.", 403

    types = {
        text(entry.get("name"))
        for entry in priority_settings.get("request_types") or []
        if isinstance(entry, dict) and entry.get("name")
    }
    if text(body.get("type")) not in types:
        return "Pick one of this server's request types.", 400

    reason = text(body.get("reason"))
    if not 2 <= len(reason) <= MEMBER_PRIORITY_REASON:
        return f"Give a reason between 2 and {MEMBER_PRIORITY_REASON} characters.", 400

    minutes = integer(body.get("time"))
    if not 1 <= minutes <= MEMBER_PRIORITY_MINUTES:
        return f"Ask for between 1 and {MEMBER_PRIORITY_MINUTES} minutes.", 400

    pending = await db.priorities_col().find_one(
        {"guild_id": context.guild_id, "user_id": context.discord_id, "status": "pending"}
    )
    if pending:
        return "You already have a priority request waiting on staff.", 409

    recent = await db.priorities_col().find_one(
        {
            "guild_id": context.guild_id,
            "user_id": context.discord_id,
            "created_at": {"$gte": now() - MEMBER_PRIORITY_FLOOR},
        }
    )
    if recent:
        return "Wait a minute before requesting another priority.", 429

    return None


@router.post("/{guild_id}/CreatePriority")
async def create_priority(context: Member, body: dict = Body(default_factory=dict)):
    stored = await settings_service.load(context.guild_id)
    priority_settings = stored.get("priorities") or {}

    if not priority_settings.get("channel_id"):
        return JSONResponse(
            {"error": "The priorities module has not been configured yet."}, status_code=400
        )

    blacklisted = {str(entry) for entry in priority_settings.get("blacklisted_roles") or []}
    member = await discord.get_member(context.guild_id, context.discord_id)
    member_roles = {str(entry) for entry in (member or {}).get("roles", [])}
    if blacklisted & member_roles:
        return JSONResponse({"error": "You cannot request priorities."}, status_code=403)

    # Community members request priorities from the public page. Staff never
    # could be refused here, and still are not; everybody else has to meet
    # what the page asks of them, since this route can be called directly.
    if not context.has_access:
        refusal = await _member_priority_refusal(context, priority_settings, member, body)
        if refusal:
            message, status = refusal
            return JSONResponse({"error": message}, status_code=status)

    cooldown = integer(priority_settings.get("cooldown"))
    if cooldown:
        recent = await db.priorities_col().find_one(
            {
                "guild_id": context.guild_id,
                "user_id": context.discord_id,
                "created_at": {"$gte": now() - cooldown},
            }
        )
        if recent:
            wait = cooldown - (now() - integer(recent.get("created_at")))
            return JSONResponse(
                {"error": "You are on cooldown for priority requests.", "retry_after": max(1, wait)},
                status_code=429,
            )

    document = {
        "_id": new_id(),
        "guild_id": context.guild_id,
        "user_id": context.discord_id,
        "username": context.username,
        "type": text(body.get("type")),
        "reason": text(body.get("reason"), "No reason given"),
        "priority_time": integer(body.get("time")),
        "priority_message": "",
        "players": [],
        "status": "pending",
        "created_at": now(),
        "comments": [],
    }
    await db.priorities_col().insert_one(document)

    await botipc.notify(
        "/send_priority",
        {
            "guild_id": int(context.guild_id),
            "priority_id": document["_id"],
            "user_id": int(context.discord_id),
            "reason": document["reason"],
            "type": document["type"],
            "time": document["priority_time"],
        },
    )

    broker.publish(context.guild_id, "newPriority", {"id": document["_id"]})
    return {"id": document["_id"]}


@router.patch("/{guild_id}/{priority_id}/UpdatePriority")
async def update_priority(context: Guild, priority_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MODERATOR, "panel.priority.update")

    status = text(body.get("status"))
    if status not in ("accepted", "denied"):
        return JSONResponse({"message": "A priority can only be accepted or denied."}, status_code=400)

    patch = {
        "status": status,
        "reviewed_by": context.discord_id,
        "reviewed_by_name": context.username,
        "reviewed_at": now(),
        "priority_time": integer(body.get("priority_time")),
        "priority_message": text(body.get("priority_message")),
    }
    if text(body.get("reason")):
        patch["review_reason"] = text(body.get("reason"))

    result = await db.priorities_col().update_one(
        {"_id": priority_id, "guild_id": context.guild_id}, {"$set": patch}
    )
    if not result.matched_count:
        return JSONResponse({"message": "That priority no longer exists."}, status_code=404)

    await botipc.notify(
        "/send_priority_dm",
        {
            "guild_id": int(context.guild_id),
            "priority_id": priority_id,
            "status": status,
            "message": patch["priority_message"],
            "minutes": patch["priority_time"],
            "reviewer_id": int(context.discord_id),
        },
    )

    broker.publish(context.guild_id, "priorityUpdated", {"id": priority_id, "status": status})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        f"{status.capitalize()} a priority", "/panel", {"id": priority_id},
    )
    return {"ok": True}


@router.post("/{guild_id}/{priority_id}/AddPriorityComment")
async def add_priority_comment(context: Guild, priority_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MODERATOR, "panel.priority.update")

    content = text(body.get("content")).strip()[:1000]
    if not content:
        return JSONResponse({"message": "Write a comment first."}, status_code=400)

    comment = {
        "id": new_id(),
        "user_id": context.discord_id,
        "username": context.username,
        "avatar_url": context.user.avatar_url,
        "content": content,
        "created_at": now(),
    }

    result = await db.priorities_col().update_one(
        {"_id": priority_id, "guild_id": context.guild_id}, {"$push": {"comments": comment}}
    )
    if not result.matched_count:
        return JSONResponse({"message": "That priority no longer exists."}, status_code=404)

    broker.publish(context.guild_id, "priorityUpdated", {"id": priority_id})
    return {"ok": True, "comment": comment}


# --- staff requests ---------------------------------------------------------


@router.get("/{guild_id}/GetActiveStaffRequests")
async def active_staff_requests(context: Guild) -> dict:
    cutoff = now() - 3600
    cursor = (
        db.staff_requests_col()
        .find({"guild_id": context.guild_id, "created_at": {"$gte": cutoff}})
        .sort("created_at", -1)
        .limit(50)
    )
    documents = await cursor.to_list(length=50)

    return {
        "data": {
            "requests": [
                {
                    "id": str(entry.get("_id", "")),
                    "user_id": str(entry.get("user_id", "")),
                    "username": text(entry.get("username"), "Unknown"),
                    "avatar": text(entry.get("avatar")),
                    "reason": text(entry.get("reason"), "No reason given"),
                    "created_at": integer(entry.get("created_at")),
                    "acked": [str(value) for value in entry.get("acked") or []],
                }
                for entry in documents
            ]
        }
    }


@router.post("/{guild_id}/AckStaffRequest/{request_id}")
async def ack_staff_request(context: Guild, request_id: str = Path()):
    context.require(permissions.MODERATOR, "panel.request.ack")

    result = await db.staff_requests_col().update_one(
        {"_id": request_id, "guild_id": context.guild_id},
        {"$addToSet": {"acked": context.discord_id}},
    )
    if not result.matched_count:
        return JSONResponse({"message": "That request no longer exists."}, status_code=404)

    # Names live alongside the ids so the To Do panel can say who answered.
    await db.staff_requests_col().update_one(
        {
            "_id": request_id,
            "guild_id": context.guild_id,
            "acked_by.id": {"$ne": context.discord_id},
        },
        {
            "$push": {
                "acked_by": {
                    "id": context.discord_id,
                    "username": context.username,
                    "at": now(),
                }
            }
        },
    )

    broker.publish(context.guild_id, "newStaffRequest", {"id": request_id})
    return {"ok": True}


@router.post("/{guild_id}/RequestAssistance")
async def request_assistance(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MODERATOR, "panel.assistance.request")

    document = {
        "_id": new_id(),
        "guild_id": context.guild_id,
        "user_id": context.discord_id,
        "username": context.username,
        "avatar": context.user.avatar_url,
        "reason": text(body.get("reason"), "No reason given")[:500],
        "created_at": now(),
        "acked": [],
    }
    await db.staff_requests_col().insert_one(document)

    await botipc.notify(
        "/send_staff_request",
        {
            "guild_id": int(context.guild_id),
            "request_id": document["_id"],
            "user_id": int(context.discord_id),
            "reason": document["reason"],
        },
    )

    broker.publish(context.guild_id, "newAssistanceRequest", {"id": document["_id"]})
    return {"ok": True, "id": document["_id"]}


# --- to do ------------------------------------------------------------------


# What each answer needs, by level or by granted key. The command behind it
# lives in `services/todo.py`, which Discord's buttons reach too.
TODO_ACTIONS: dict[str, tuple[int, str]] = {
    "dismiss": (permissions.MODERATOR, "panel.todo.resolve"),
    "complete": (permissions.MODERATOR, "panel.todo.resolve"),
    "kick": (permissions.MODERATOR, "panel.player.kick"),
    "ban": (permissions.ADMINISTRATOR, "panel.player.ban"),
}


@router.get("/{guild_id}/GetTodo")
async def get_todo(context: Guild) -> dict:
    context.require(permissions.MODERATOR, "panel.todo.view")
    return await todo.feed(context.guild_id)


@router.post("/{guild_id}/ResolveTodo/{item_id}")
async def resolve_todo(context: Guild, item_id: str = Path(), body: dict = Body(default_factory=dict)):
    """Answer one raised item from the panel."""
    action = text(body.get("action"))
    entry = TODO_ACTIONS.get(action)
    if not entry:
        return JSONResponse({"message": "Unknown action."}, status_code=400)

    level, key = entry
    context.require(level, key)

    status, message = await todo.answer(
        context.guild_id,
        item_id,
        action,
        by_id=context.discord_id,
        by_username=context.username,
    )
    if status != 200:
        return JSONResponse({"message": message}, status_code=status)

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        f"Answered a to do item with {action}", "/panel", {"id": item_id},
    )

    return {"ok": True}


# --- announcements ----------------------------------------------------------


@router.post("/{guild_id}/GlobalMessage")
async def global_message(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT)

    content = text(body.get("content")).strip()[:2000]
    if not content:
        return JSONResponse({"message": "Write an announcement first."}, status_code=400)

    broker.publish(
        context.guild_id,
        "globalMessage",
        {"content": content, "by": context.username, "at": now()},
    )
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Sent a panel announcement", "/panel", {"content": content},
    )
    return {"ok": True}


# --- panel command log ------------------------------------------------------


@router.get("/{guild_id}/GetPanelCommands")
async def panel_commands(
    context: Guild, limit: int = Query(default=300), command: str = Query(default="")
) -> dict:
    query: dict = {"guild_id": context.guild_id}
    if command:
        query["command"] = command

    cursor = db.panel_commands_col().find(query).sort("epoch", -1).limit(max(1, min(500, limit)))
    documents = await cursor.to_list(length=None)

    return {
        "commands": [
            {
                "command": text(entry.get("command")),
                "target": text(entry.get("target")),
                "by": text(entry.get("by")),
                "by_id": str(entry.get("by_id", "")),
                "epoch": integer(entry.get("epoch")),
            }
            for entry in documents
        ]
    }


@router.post("/{guild_id}/LogPanelCommand")
async def log_panel_command(context: Guild, body: dict = Body(default_factory=dict)):
    await db.panel_commands_col().insert_one(
        {
            "_id": new_id(),
            "guild_id": context.guild_id,
            "command": text(body.get("command")),
            "target": text(body.get("target")),
            "by": text(body.get("by"), context.username),
            "by_id": context.discord_id,
            "epoch": now(),
        }
    )
    return {"ok": True}


# --- in-game commands -------------------------------------------------------


async def _run_player_command(context: Guild, action: str, target: str):
    entry = PLAYER_COMMANDS.get(action)
    if not entry:
        return JSONResponse({"message": "Unknown player action."}, status_code=404)

    name, template, level = entry
    context.require(level, f"panel.player.{name}")

    if not target:
        return JSONResponse({"message": "Unknown player."}, status_code=400)

    values = {"target": target}
    if "{executor}" in template:
        executor = await roblox.name_for_discord(context.guild_id, context.discord_id)
        if not executor:
            return JSONResponse(
                {
                    "message": "We could not work out your ROBLOX username. Link your account in "
                    "Settings, or set your Discord nickname to your ROBLOX username."
                },
                status_code=400,
            )
        values["executor"] = executor

    status, body = await prc.run_command(context.guild_id, template.format(**values))
    if status != 200:
        message = text(body.get("message")) or "That action failed."
        return JSONResponse({"message": message}, status_code=429 if status == 429 else 400)

    await db.panel_commands_col().insert_one(
        {
            "_id": new_id(),
            "guild_id": context.guild_id,
            "command": name,
            "target": target,
            "by": context.username,
            "by_id": context.discord_id,
            "epoch": now(),
        }
    )
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        f"Ran :{name} in game", "/panel", {"target": target},
    )

    return {"ok": True}


@router.post("/{guild_id}/RunCommand")
async def run_custom_command(context: Guild, body: dict = Body(default_factory=dict)):
    """Run an arbitrary command in the linked server.

    Management only, matching the bot's own `erlc command`. Everything run this
    way is logged and audited, because it is the one action here that is not
    constrained to a known verb.
    """
    context.require(permissions.MANAGEMENT, "panel.command.run")

    command = text(body.get("command")).strip()
    if not command:
        return JSONResponse({"message": "Type a command to run."}, status_code=400)

    if len(command) > 200:
        return JSONResponse({"message": "That command is too long."}, status_code=400)

    if not command.startswith(":"):
        command = f":{command}"

    status, reply = await prc.run_command(context.guild_id, command)
    if status != 200:
        message = text(reply.get("message")) or "That command failed."
        return JSONResponse({"message": message}, status_code=429 if status == 429 else 400)

    await db.panel_commands_col().insert_one(
        {
            "_id": new_id(),
            "guild_id": context.guild_id,
            "command": command,
            "target": "",
            "by": context.username,
            "by_id": context.discord_id,
            "epoch": now(),
        }
    )
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Ran a command in game", "/panel", {"command": command},
    )

    return {"ok": True, "command": command}


def _register_player_command(action: str) -> None:
    async def handler(context: Guild, target: str = Path()):
        return await _run_player_command(context, action, target)

    handler.__name__ = f"player_{action}"
    router.add_api_route(
        f"/{{guild_id}}/{action}/{{target}}", handler, methods=["POST"], tags=["panel"]
    )


for _action in PLAYER_COMMANDS:
    _register_player_command(_action)


@router.post("/{guild_id}/UnbanERLCPlayer/{targets}")
async def unban_players(context: Guild, targets: str = Path()):
    context.require(permissions.ADMINISTRATOR, "panel.player.ban")

    ids = [entry.strip() for entry in targets.split(",") if entry.strip()]
    if not ids:
        return JSONResponse({"message": "Pick at least one banned player."}, status_code=400)

    # `:unban` takes a comma separated list, so this is one command rather than
    # one per player. At one command per five seconds, looping would run well
    # past the frontend's request timeout.
    status, body = await prc.run_command(context.guild_id, f":unban {','.join(ids)}")
    if status != 200:
        message = text(body.get("message")) or "That action failed."
        return JSONResponse({"message": message}, status_code=429 if status == 429 else 400)

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Unbanned players in game", "/panel", {"count": len(ids)},
    )
    return {"ok": True, "unbanned": len(ids)}
