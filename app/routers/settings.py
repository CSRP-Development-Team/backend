import logging
import secrets

from fastapi import APIRouter, Body, Path, Query
from fastapi.responses import JSONResponse

from app import config
from app.core import db, permissions
from app.core.audit import record
from app.core.auth import Guild, Member, StaffGuild
from app.core.util import integer, jsonable, new_id, now, text
from app.services import botipc, settings as settings_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["settings"])


def _denied() -> JSONResponse:
    return JSONResponse({"message": "Only management can change these settings."}, status_code=403)


@router.get("/{guild_id}/GetServerSettings")
async def get_settings(context: Guild) -> dict:
    return await settings_service.load(context.guild_id)


@router.patch("/{guild_id}/SaveServerSettings")
async def save_settings(
    context: Guild,
    patch: dict = Body(default_factory=dict),
    section: str = Query(default=""),
):
    if not context.at_least(permissions.MANAGEMENT) and not (
        section and context.grants(permissions.manage_key(section))
    ):
        return _denied()

    try:
        await settings_service.save(context.guild_id, patch)
    except Exception as exc:
        logger.warning("Saving settings for guild %s failed: %s", context.guild_id, exc)
        return JSONResponse({"message": "Could not save your settings, try again."}, status_code=502)

    await record(
        context.guild_id,
        context.discord_id,
        context.username,
        context.level,
        f"Updated {section or 'server'} settings",
        f"/dashboard/{section}" if section else "/dashboard",
        {"sections": sorted(patch.keys())},
    )

    return {"ok": True}


# --- documentation types ----------------------------------------------------


@router.get("/{guild_id}/GetDocumentationTypes")
async def documentation_types(context: Guild) -> dict:
    cursor = db.documentation_col().find({"guild_id": context.guild_id})
    entries = await cursor.to_list(length=None)

    return {
        "documentation_types": [
            {
                "id": str(entry.get("id") or entry.get("_id")),
                "name": text(entry.get("name")),
                "url": text(entry.get("url")),
                "punishmentLevel": integer(entry.get("punishmentLevel")),
                "faviconURL": text(entry.get("faviconURL")),
            }
            for entry in entries
        ]
    }


@router.post("/{guild_id}/CreateDocumentationType")
async def create_documentation(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.punishments.manage")

    entry = {
        "_id": new_id(),
        "id": new_id(),
        "guild_id": context.guild_id,
        "name": text(body.get("name")).strip()[:100],
        "url": text(body.get("url")).strip()[:500],
        "punishmentLevel": integer(body.get("punishmentLevel")),
        "faviconURL": text(body.get("faviconURL")).strip()[:500],
        "created_at": now(),
    }
    entry["id"] = entry["_id"]

    if not entry["name"] or not entry["url"].startswith("https://"):
        return JSONResponse(
            {"message": "A documentation type needs a name and an https link."}, status_code=400
        )

    await db.documentation_col().insert_one(entry)
    return {"documentation_type": jsonable({key: entry[key] for key in entry if key != "_id"})}


@router.patch("/{guild_id}/{entry_id}/EditDocumentationType")
async def edit_documentation(context: Guild, entry_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.punishments.manage")

    result = await db.documentation_col().update_one(
        {"id": entry_id, "guild_id": context.guild_id},
        {
            "$set": {
                "name": text(body.get("name")).strip()[:100],
                "url": text(body.get("url")).strip()[:500],
                "punishmentLevel": integer(body.get("punishmentLevel")),
            }
        },
    )
    if not result.matched_count:
        return JSONResponse({"message": "That documentation type no longer exists."}, status_code=404)

    return {"ok": True}


@router.delete("/{guild_id}/{entry_id}/DeleteDocumentationType")
async def delete_documentation(context: Guild, entry_id: str = Path()):
    context.require(permissions.MANAGEMENT, "dashboard.punishments.manage")

    await db.documentation_col().delete_one({"id": entry_id, "guild_id": context.guild_id})
    return {"ok": True}


# --- priorities -------------------------------------------------------------


@router.get("/{guild_id}/GetPrioritySettings")
async def priority_settings(context: Guild) -> dict:
    stored = await settings_service.load(context.guild_id)
    return jsonable(stored.get("priorities") or {})


@router.post("/{guild_id}/SavePrioritySettings")
async def save_priority_settings(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.priorities.manage")

    await settings_service.save(context.guild_id, {"priorities": body})
    await record(
        context.guild_id,
        context.discord_id,
        context.username,
        context.level,
        "Updated priority settings",
        "/dashboard/priorities",
    )
    return {"ok": True}


@router.get("/{guild_id}/GetPriorityRequestOptions")
async def priority_request_options(context: Member) -> dict:
    stored = await settings_service.load(context.guild_id)
    priorities = stored.get("priorities") or {}

    return {
        "enabled": bool(priorities.get("channel_id")),
        "request_types": jsonable(priorities.get("request_types") or []),
    }


# --- punishment types -------------------------------------------------------


async def _punishment_types(guild_id: str) -> list[dict]:
    document = await db.punishment_types_col().find_one({"_id": int(guild_id)}) or {}
    return [entry for entry in document.get("types") or [] if isinstance(entry, dict)]


@router.get("/{guild_id}/GetServerPunishmentTypes")
async def punishment_type_names(context: Guild) -> dict:
    types = await _punishment_types(context.guild_id)
    names = [text(entry.get("name")) for entry in types if text(entry.get("name"))]
    return {"PunishmentTypes": names or ["Warning", "Kick", "Ban", "BOLO"]}


@router.get("/{guild_id}/GetServerPunishmentTypesWithChannel")
async def punishment_types_with_channel(context: Guild) -> dict:
    types = await _punishment_types(context.guild_id)
    return {
        "PunishmentTypes": [
            {
                "id": text(entry.get("id")) or text(entry.get("name")),
                "name": text(entry.get("name")),
                "channel": str(entry.get("channel") or ""),
            }
            for entry in types
        ]
    }


@router.post("/{guild_id}/SavePunishmentType")
async def create_punishment_type(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.punishments.manage")

    name = text(body.get("name")).strip()[:50]
    if not name:
        return JSONResponse({"message": "A punishment type needs a name."}, status_code=400)

    types = await _punishment_types(context.guild_id)
    if any(text(entry.get("name")).lower() == name.lower() for entry in types):
        return JSONResponse({"message": f"{name} already exists."}, status_code=409)

    entry = {
        "id": new_id(),
        "name": name,
        "channel": str(body.get("channel") or ""),
        "type": text(body.get("type"), "warn"),
    }

    await db.punishment_types_col().update_one(
        {"_id": int(context.guild_id)}, {"$push": {"types": entry}}, upsert=True
    )
    return {"ok": True, "PunishmentType": entry}


@router.patch("/{guild_id}/EditPunishmentType/{type_id}")
async def edit_punishment_type(context: Guild, type_id: str = Path(), body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.punishments.manage")

    types = await _punishment_types(context.guild_id)
    updated = []
    found = False

    for entry in types:
        if text(entry.get("id")) == type_id or text(entry.get("name")) == type_id:
            found = True
            entry = {
                **entry,
                "name": text(body.get("name"), text(entry.get("name")))[:50],
                "channel": str(body.get("channel") or ""),
            }
        updated.append(entry)

    if not found:
        return JSONResponse({"message": "That punishment type no longer exists."}, status_code=404)

    await db.punishment_types_col().update_one(
        {"_id": int(context.guild_id)}, {"$set": {"types": updated}}, upsert=True
    )
    return {"ok": True}


@router.delete("/{guild_id}/DeletePunishmentType/{type_id}")
async def delete_punishment_type(context: Guild, type_id: str = Path()):
    context.require(permissions.MANAGEMENT, "dashboard.punishments.manage")

    types = await _punishment_types(context.guild_id)
    remaining = [
        entry
        for entry in types
        if text(entry.get("id")) != type_id and text(entry.get("name")) != type_id
    ]

    await db.punishment_types_col().update_one(
        {"_id": int(context.guild_id)}, {"$set": {"types": remaining}}, upsert=True
    )
    return {"ok": True}


# --- custom permissions -----------------------------------------------------


@router.get("/{guild_id}/permissions/me")
async def my_permissions(context: Guild) -> dict:
    return {
        "mode": context.mode,
        "level": context.level,
        "permissions": context.granted,
    }


@router.get("/{guild_id}/permissions/catalogue")
async def permission_catalogue(context: Guild) -> dict:
    return {"groups": permissions.catalogue()}


@router.get("/{guild_id}/permissions")
async def guild_permissions(context: Guild) -> dict:
    stored = await permissions.custom_config(context.guild_id)
    return {"mode": stored["mode"], "roles": jsonable(stored["roles"])}


@router.patch("/{guild_id}/permissions")
async def save_guild_permissions(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.permissions.manage")

    allowed = permissions.known_keys()
    roles = []

    for raw in body.get("roles") or []:
        if not isinstance(raw, dict):
            continue
        granted = {
            key: True
            for key, value in (raw.get("permissions") or {}).items()
            if value is True and key in allowed
        }
        roles.append(
            {
                "id": text(raw.get("id")) or new_id(),
                "name": text(raw.get("name"))[:50],
                "color": text(raw.get("color"))[:20],
                "discord_role_ids": [
                    str(entry) for entry in raw.get("discord_role_ids") or [] if str(entry).isdigit()
                ],
                "permissions": granted,
            }
        )

    mode = "custom" if roles else "default"
    await db.permissions_col().update_one(
        {"_id": context.guild_id}, {"$set": {"mode": mode, "roles": roles}}, upsert=True
    )
    permissions.forget_custom(context.guild_id)

    await record(
        context.guild_id,
        context.discord_id,
        context.username,
        context.level,
        "Updated custom permissions",
        "/dashboard/permissions",
        {"roles": len(roles)},
    )

    return {"ok": True, "mode": mode}


# --- verification -----------------------------------------------------------


@router.post("/{guild_id}/verification/message")
async def post_verification_message(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, "dashboard.verification.manage")

    stored = await settings_service.load(context.guild_id)
    verification = stored.get("verification") or {}

    status, reply = await botipc.post(
        "/send_verification_message",
        {"guild_id": int(context.guild_id), "channel_id": verification.get("channel_id")},
    )
    if status >= 400:
        return JSONResponse(
            {"message": text(reply.get("detail")) or "Could not post the verify message, try again."},
            status_code=502,
        )

    return {"ok": True}


# --- PRC webhook token ------------------------------------------------------


@router.post("/{guild_id}/GenerateWebhookToken")
async def generate_webhook_token(context: Guild):
    context.require(permissions.MANAGEMENT, "dashboard.game-logging.manage")

    token = secrets.token_urlsafe(24)
    await db.webhook_tokens_col().update_one(
        {"_id": context.guild_id},
        {"$set": {"token": token, "guild_id": context.guild_id, "created_at": now()}},
        upsert=True,
    )
    await settings_service.save(context.guild_id, {"game_security": {"webhook_token": token}})

    return {"webhook_token": token, "url": f"{config.BACKEND_PUBLIC_URL}/webhook/prc/{token}"}


# --- historic logs and rollback --------------------------------------------


@router.get("/{guild_id}/GetHistoricLogs")
async def historic_logs(context: Guild) -> dict:
    cursor = db.saved_logs_col().find({"guild_id": int(context.guild_id)}).sort("_id", -1).limit(50)
    documents = await cursor.to_list(length=50)
    return {"Logs": jsonable(documents)}


def _rollback_actions(logs: list[dict], since: int, omit: list[str]) -> list[dict]:
    """Pair each in-game command with the command that undoes it."""
    reverse = {
        "ban": "unban",
        "jail": "unjail",
        "wanted": "unwanted",
        "mod": "unmod",
        "admin": "unadmin",
        "helper": "unhelper",
        "pm": "",
        "kill": "",
        "kick": "",
    }

    actions = []
    for entry in logs:
        timestamp = integer(entry.get("timestamp"))
        if timestamp < since:
            continue

        command = text(entry.get("command"))
        verb = command.lstrip(":").split(" ")[0].lower()
        if not verb or verb in omit:
            continue

        opposite = reverse.get(verb)
        if not opposite:
            continue

        target = " ".join(command.split(" ")[1:2])
        actions.append(
            {
                "original_command": command,
                "reverse_command": f":{opposite} {target}".strip(),
                "time_executed": timestamp,
                "executed_by": text(entry.get("username"), "Unknown"),
            }
        )

    return actions


async def _flat_logs(guild_id: str) -> list[dict]:
    documents = await db.saved_logs_col().find({"guild_id": int(guild_id)}).to_list(length=None)
    entries: list[dict] = []
    for document in documents:
        for entry in document.get("logs") or []:
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


@router.get("/{guild_id}/GetPremortem")
async def rollback_premortem(
    context: Guild, time: int = Query(default=0), omit: str = Query(default="")
) -> dict:
    context.require(permissions.MANAGEMENT, "dashboard.mass-actions.manage")

    logs = await _flat_logs(context.guild_id)
    skipped = [entry.strip().lower() for entry in omit.split(",") if entry.strip()]

    return {"ActionsToTake": _rollback_actions(logs, time, skipped)}


def _empty_progress() -> dict:
    return {
        "in_progress": False,
        "total_commands": 0,
        "completed_count": 0,
        "failure_count": 0,
        "success_count": 0,
        "percent_done": 0,
        "current_command": "",
        "has_failed": False,
        "error": "",
        "commands": [],
    }


@router.get("/{guild_id}/RollbackCommands")
async def start_rollback(
    context: Guild, time: int = Query(default=0), omit: str = Query(default="")
):
    context.require(permissions.MANAGEMENT, "dashboard.mass-actions.manage")

    logs = await _flat_logs(context.guild_id)
    skipped = [entry.strip().lower() for entry in omit.split(",") if entry.strip()]
    actions = _rollback_actions(logs, time, skipped)

    progress = {
        **_empty_progress(),
        "in_progress": bool(actions),
        "total_commands": len(actions),
        "commands": [
            {"command": action["reverse_command"], "completed": False, "success": False, "error": ""}
            for action in actions
        ],
    }

    await db.rollbacks_col().update_one(
        {"_id": context.guild_id},
        {"$set": {"progress": progress, "started_at": now(), "started_by": context.discord_id}},
        upsert=True,
    )

    from app.services.rollback import run_rollback

    run_rollback(context.guild_id, actions)

    await record(
        context.guild_id,
        context.discord_id,
        context.username,
        context.level,
        "Started a command rollback",
        "/dashboard/mass-actions",
        {"commands": len(actions), "since": time},
    )

    return {"Progress": progress}


@router.get("/{guild_id}/GetRollbackProgress")
async def rollback_progress(context: Guild) -> dict:
    document = await db.rollbacks_col().find_one({"_id": context.guild_id}) or {}
    return {"Progress": jsonable(document.get("progress") or _empty_progress())}
