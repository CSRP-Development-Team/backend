"""Departments, from both sides.

`/{guild_id}/Departments...` is the main server's management creating,
editing and linking its departments. `/Departments/...` is a department's own
members using it, with access decided per department by
`departments.access`, not by their standing in the main server.
"""

import logging

from fastapi import APIRouter, Body, Path
from fastapi.responses import JSONResponse

from app.core import db
from app.core.audit import record
from app.core.auth import CurrentUser, ManagementGuild, hash_token
from app.core.util import text
from app.services import department_deployments, department_records, department_shifts, departments, discord

logger = logging.getLogger(__name__)

router = APIRouter(tags=["departments"])

SECTION = "departments"


def _missing() -> JSONResponse:
    return JSONResponse({"message": "That department no longer exists."}, status_code=404)


def _refused() -> JSONResponse:
    return JSONResponse({"message": "You do not have access to that department."}, status_code=403)


async def _with_server(document: dict) -> dict:
    payload = departments.serialise(document)
    guild_id = payload["guild_id"]
    server = await discord.get_guild(guild_id) if guild_id else None
    payload["server"] = (
        {
            "id": guild_id,
            "name": text((server or {}).get("name")),
            "icon_url": (
                f"https://cdn.discordapp.com/icons/{guild_id}/{server['icon']}.png?size=128"
                if (server or {}).get("icon")
                else ""
            ),
            "members": int((server or {}).get("approximate_member_count") or 0),
        }
        if guild_id
        else None
    )
    return payload


async def _user_guilds(token: str) -> list[dict]:
    document = await db.panel_sessions_col().find_one({"token": hash_token(token)})
    access_token = (document or {}).get("access_token", "")
    return await discord.current_guilds(access_token) if access_token else []


# --- the main server's management ---------------------------------------------


@router.get("/{guild_id}/Departments")
async def list_departments(context: ManagementGuild) -> dict:
    return {
        "departments": [await _with_server(entry) for entry in await departments.for_server(context.guild_id)],
        "permissions": departments.PERMISSIONS,
        "teams": list(departments.TEAMS),
    }


@router.post("/{guild_id}/Departments")
async def create_department(context: ManagementGuild, body: dict = Body(default_factory=dict)):
    try:
        document = await departments.create(context.guild_id, body, context.discord_id)
    except ValueError as error:
        return JSONResponse({"message": str(error)}, status_code=400)

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Created a department", f"/dashboard/{SECTION}", {"name": document["name"]},
    )
    return {"ok": True, "department": await _with_server(document)}


@router.get("/{guild_id}/Departments/Linkable")
async def linkable_servers(context: ManagementGuild) -> dict:
    servers = await departments.linkable_servers(
        context.guild_id, await _user_guilds(context.user.token), context.discord_id
    )
    return {"servers": servers}


@router.patch("/{guild_id}/Departments/{department_id}")
async def update_department(
    context: ManagementGuild, department_id: str = Path(), body: dict = Body(default_factory=dict)
):
    document = await departments.find(department_id, context.guild_id)
    if not document:
        return _missing()

    try:
        document = await departments.update_details(document, body)
    except ValueError as error:
        return JSONResponse({"message": str(error)}, status_code=400)

    return {"ok": True, "department": await _with_server(document)}


@router.delete("/{guild_id}/Departments/{department_id}")
async def delete_department(context: ManagementGuild, department_id: str = Path()):
    document = await departments.find(department_id, context.guild_id)
    if not document:
        return _missing()

    await departments.remove(document)
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Deleted a department", f"/dashboard/{SECTION}", {"name": text(document.get("name"))},
    )
    return {"ok": True}


@router.post("/{guild_id}/Departments/{department_id}/Link")
async def link_department(
    context: ManagementGuild, department_id: str = Path(), body: dict = Body(default_factory=dict)
):
    document = await departments.find(department_id, context.guild_id)
    if not document:
        return _missing()

    server_id = str(body.get("server_id") or "")
    allowed = await departments.linkable_servers(
        context.guild_id, await _user_guilds(context.user.token), context.discord_id
    )
    if server_id not in {entry["id"] for entry in allowed}:
        return JSONResponse(
            {
                "message": (
                    "That server cannot be linked. CSRP Moderation has to be in it, you have to be "
                    "its management, and it cannot already belong to another department."
                )
            },
            status_code=400,
        )

    await departments.link(document, server_id)
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Linked a department server", f"/dashboard/{SECTION}",
        {"department": text(document.get("name")), "server": server_id},
    )
    return {"ok": True, "department": await _with_server({**document, "guild_id": server_id})}


@router.post("/{guild_id}/Departments/{department_id}/Unlink")
async def unlink_department(context: ManagementGuild, department_id: str = Path()):
    document = await departments.find(department_id, context.guild_id)
    if not document:
        return _missing()

    await departments.unlink(document)
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Unlinked a department server", f"/dashboard/{SECTION}",
        {"department": text(document.get("name"))},
    )
    return {"ok": True}


# --- a department's own members -----------------------------------------------


@router.get("/Departments/Mine")
async def my_departments(user: CurrentUser) -> dict:
    found = []
    for document, held in await departments.mine(user.discord_id):
        found.append({**await _with_server(document), "permissions": sorted(held)})
    return {"departments": found}


@router.get("/Departments/{department_id}/Overview")
async def department_overview(user: CurrentUser, department_id: str = Path()):
    document = await departments.find(department_id)
    if not document:
        return _missing()

    held = await departments.access(document, user.discord_id)
    if "department.view" not in held:
        return _refused()

    return {
        "department": await _with_server(document),
        "permissions": sorted(held),
        "catalog": departments.PERMISSIONS,
        "teams": list(departments.TEAMS),
        "shifts": department_shifts.settings(document),
        "records": department_records.settings(document),
        "deployments": department_deployments.settings(document),
    }


@router.get("/Departments/{department_id}/Roles")
async def department_roles(user: CurrentUser, department_id: str = Path()):
    document = await departments.find(department_id)
    if not document:
        return _missing()
    if "settings.manage" not in await departments.access(document, user.discord_id):
        return _refused()

    guild_id = text(document.get("guild_id"))
    if not guild_id:
        return {"roles": []}

    roles = await discord.get_roles(guild_id)
    return {
        "roles": [
            {"id": str(role.get("id")), "name": text(role.get("name")), "colour": int(role.get("color") or 0), "position": int(role.get("position") or 0)}
            for role in sorted(roles, key=lambda entry: -int(entry.get("position") or 0))
            if str(role.get("id")) != guild_id and not role.get("managed")
        ]
    }


@router.patch("/Departments/{department_id}/Settings")
async def save_department_settings(
    user: CurrentUser, department_id: str = Path(), body: dict = Body(default_factory=dict)
):
    document = await departments.find(department_id)
    if not document:
        return _missing()
    if "settings.manage" not in await departments.access(document, user.discord_id):
        return _refused()

    guild_id = text(document.get("guild_id"))
    if not guild_id:
        return JSONResponse(
            {"message": "Link the department's server before setting up its ranks and roles."},
            status_code=409,
        )

    role_ids = {str(role.get("id")) for role in await discord.get_roles(guild_id)}
    try:
        ranks = departments.clean_ranks(body.get("ranks"), role_ids)
        access_roles = departments.clean_access_roles(body.get("access_roles"), role_ids)
        extra: dict = {}
        if {"shifts", "records", "deployments"} & set(body):
            channel_ids = {str(channel.get("id")) for channel in await discord.get_channels(guild_id) or []}
            if "shifts" in body:
                extra["shifts"] = department_shifts.clean_settings(body.get("shifts"), role_ids, channel_ids)
            if "records" in body:
                extra["records"] = department_records.clean_settings(body.get("records"), role_ids, channel_ids)
            if "deployments" in body:
                extra["deployments"] = department_deployments.clean_settings(
                    body.get("deployments"), role_ids, channel_ids
                )
        if "details" in body:
            document = await departments.update_details(document, body.get("details") or {})
    except ValueError as error:
        return JSONResponse({"message": str(error)}, status_code=400)

    await departments.save_settings(document, ranks, access_roles, extra)
    return {"ok": True}
