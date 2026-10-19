"""Department deployments, from the department site and from the bot.

Hosting needs `deployments.host`, asking for one `deployments.request`, and
attending only being in the department. Ending somebody else's deployment,
taking one off quota and changing attendance need `deployments.manage`. The
`/Departments/Internal` route is the bot's, for the deploy commands and the
Attending button.
"""

import logging

from fastapi import APIRouter, Body, Depends, Path, Query
from fastapi.responses import JSONResponse

from app.core.auth import CurrentUser, require_static_token
from app.core.util import integer, text
from app.services import department_deployments as deployments
from app.services import department_shifts as shifts
from app.services import departments

logger = logging.getLogger(__name__)

router = APIRouter(tags=["departments"])
internal = APIRouter(tags=["departments"], dependencies=[Depends(require_static_token)])

NEEDS = {
    "start": "deployments.host",
    "end": "department.view",
    "attend": "department.view",
    "request": "deployments.request",
    "exclude": "deployments.manage",
    "include": "deployments.manage",
    "remove": "deployments.manage",
}


def _missing() -> JSONResponse:
    return JSONResponse({"message": "That department no longer exists."}, status_code=404)


def _refused() -> JSONResponse:
    return JSONResponse({"message": "You do not have permission to do that."}, status_code=403)


async def _with_people(document: dict, entries: list[dict]) -> list[dict]:
    ids = set()
    for entry in entries:
        ids.add(text(entry.get("host_id")))
        ids |= {text(person.get("user_id")) for person in entry.get("attendees") or []}
    people = await shifts.roster(document, sorted(entry for entry in ids if entry))

    def person(user_id: str) -> dict:
        found = people.get(user_id) or {}
        return {
            "user_id": user_id,
            "name": found.get("name") or "Unknown member",
            "avatar_url": found.get("avatar_url") or "",
            "callsign": found.get("callsign") or "",
        }

    rows = []
    for entry in entries:
        row = deployments.serialise(entry)
        rows.append(
            {
                **row,
                "host": person(row["host_id"]),
                "attendees": [{**person(item["user_id"]), "at": item["at"]} for item in row["attendees"]],
            }
        )
    return rows


async def _act(document: dict, held: set[str], user_id: str, action: str, body: dict) -> dict:
    """Runs a deployment action for `user_id`, raising DeploymentError when it cannot."""
    department_id = text(document.get("_id"))
    deployment_id = text(body.get("deployment_id"))

    if action == "start":
        return {"deployment": deployments.serialise(await deployments.start(document, user_id))}

    if action == "end":
        running = (
            await deployments.find(department_id, deployment_id) if deployment_id else await deployments.active(department_id)
        )
        if not running or integer(running.get("ended_at")):
            raise deployments.DeploymentError("No deployment is running.")
        if text(running.get("host_id")) != user_id and "deployments.manage" not in held:
            raise deployments.DeploymentError("Only the host or a deployment manager can end this deployment.")
        return {"deployment": deployments.serialise(await deployments.end(document, user_id, text(running["_id"])))}

    if action == "attend":
        deployment, attending = await deployments.attend(document, user_id, deployment_id)
        return {"deployment": deployments.serialise(deployment), "attending": attending}

    if action == "request":
        return {"request_ready": await deployments.request(document, user_id)}

    if action in ("exclude", "include"):
        deployment = await deployments.set_excluded(document, deployment_id, action == "exclude", user_id)
        return {"deployment": deployments.serialise(deployment)}

    if action == "remove":
        target = text(body.get("user_id"))
        if not target.isdigit():
            raise deployments.DeploymentError("Pick a member.")
        deployment = await deployments.remove_attendee(document, deployment_id, target, user_id)
        return {"deployment": deployments.serialise(deployment)}

    raise deployments.DeploymentError("Unknown action.")


# --- the site ----------------------------------------------------------------


@router.get("/Departments/{department_id}/Deployments")
async def deployment_overview(user: CurrentUser, department_id: str = Path(), before: int = Query(default=0)):
    document = await departments.find(department_id)
    if not document:
        return _missing()
    held = await departments.access(document, user.discord_id)
    if "department.view" not in held:
        return _refused()

    department_id = text(document.get("_id"))
    begin, finish = shifts.week(shifts.settings(document))
    mine = (await deployments.totals(department_id, begin, finish)).get(user.discord_id) or {"hosted": 0, "attended": 0}
    running = await deployments.active(department_id)
    owed = shifts.quotas(document, await shifts.member_roles(document, user.discord_id))
    past = await deployments.history(department_id, max(0, before))

    return {
        "active": (await _with_people(document, [running]))[0] if running else None,
        "history": await _with_people(document, past),
        "me": {
            **mine,
            "user_id": user.discord_id,
            "host_quota": owed["host_quota"] if "deployments.host" in held else 0,
            "attend_quota": owed["attend_quota"],
        },
        "request_ready": deployments.request_ready(document),
        "permissions": sorted(held),
    }


@router.post("/Departments/{department_id}/Deployments/{action}")
async def deployment_action(
    user: CurrentUser, department_id: str = Path(), action: str = Path(), body: dict = Body(default_factory=dict)
):
    document = await departments.find(department_id)
    if not document:
        return _missing()

    action = action.lower()
    needs = NEEDS.get(action)
    if not needs:
        return JSONResponse({"message": "Unknown action."}, status_code=400)
    held = await departments.access(document, user.discord_id)
    if needs not in held:
        return _refused()

    try:
        result = await _act(document, held, user.discord_id, action, body)
    except deployments.DeploymentError as error:
        return JSONResponse({"message": str(error)}, status_code=400)
    return {"ok": True, **result}


# --- the bot -----------------------------------------------------------------


@internal.post("/Departments/Internal/Deployment")
async def bot_deployment(body: dict = Body(default_factory=dict)):
    """The deploy commands and the Attending button in a department server.

    `action` is `start`, `end`, `attend` or `request`. A request made from
    somewhere other than the request channel is refused when one is set.
    """
    guild_id = text(body.get("guild_id"))
    user_id = text(body.get("user_id"))
    action = text(body.get("action")).lower()

    department_id = await departments.department_of_server(guild_id)
    document = await departments.find(department_id) if department_id else None
    if not document or not user_id.isdigit():
        return JSONResponse({"message": "This server is not a department server."}, status_code=404)

    held = await departments.access(document, user_id)
    needs = NEEDS.get(action) if action in ("start", "end", "attend", "request") else None
    if not needs:
        return JSONResponse({"message": "Unknown action."}, status_code=400)
    if needs not in held:
        message = {
            "deployments.host": "You cannot host deployments in this department.",
            "deployments.request": "You cannot ask for deployments in this department.",
        }.get(needs, "You are not a member of this department.")
        return JSONResponse({"message": message}, status_code=403)

    request_channel = deployments.settings(document)["request_channel"]
    if action == "request" and request_channel and text(body.get("channel_id")) != request_channel:
        return JSONResponse({"message": f"Ask for deployments in <#{request_channel}>."}, status_code=400)

    try:
        result = await _act(document, held, user_id, action, body)
    except deployments.DeploymentError as error:
        return JSONResponse({"message": str(error)}, status_code=400)
    return {"ok": True, **result, "department": {"name": text(document.get("name")), "colour": text(document.get("colour"))}}
