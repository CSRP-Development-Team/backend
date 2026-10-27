"""Department leaves of absence, from the bot.

Any member may ask for leave, see their own and see who is away. Answering a
request, and ending or looking at somebody else's leave, need `loa.manage`. A
member may withdraw their own waiting request or come back early.
"""

import logging

from fastapi import APIRouter, Body, Depends
from fastapi.responses import JSONResponse

from app.core.auth import require_static_token
from app.core.util import integer, text
from app.services import department_loas as loas
from app.services import departments

logger = logging.getLogger(__name__)

internal = APIRouter(tags=["departments"], dependencies=[Depends(require_static_token)])


@internal.post("/Departments/Internal/Loa")
async def bot_loa(body: dict = Body(default_factory=dict)):
    """The leave commands and the Accept and Deny buttons in a department server.

    `action` is `request`, `view`, `active`, `accept`, `deny`, `end` or `admin`.
    """
    guild_id = text(body.get("guild_id"))
    user_id = text(body.get("user_id"))
    action = text(body.get("action")).lower()

    department_id = await departments.department_of_server(guild_id)
    document = await departments.find(department_id) if department_id else None
    if not document or not user_id.isdigit():
        return JSONResponse({"message": "This server is not a department server."}, status_code=404)

    held = await departments.access(document, user_id)
    if "department.view" not in held:
        return JSONResponse({"message": "You are not a member of this department."}, status_code=403)

    config = loas.settings(document)
    if not config["enabled"]:
        return JSONResponse({"message": "Leave requests are not turned on in this department."}, status_code=400)

    department_id = text(document.get("_id"))
    target = text(body.get("target_id")) or user_id
    if not target.isdigit():
        return JSONResponse({"message": "Pick a member."}, status_code=400)
    manager = "loa.manage" in held
    payload = {
        "department": {"name": text(document.get("name")), "colour": text(document.get("colour"))},
        "settings": config,
    }

    try:
        if action == "request":
            loa = await loas.request(
                document, user_id, integer(body.get("seconds")), body.get("reason"), integer(body.get("starts_in"))
            )
            return {**payload, "loa": loas.serialise(loa)}

        if action == "view":
            loa = await loas.current(department_id, user_id)
            return {**payload, "loa": loas.serialise(loa) if loa else None}

        if action == "active":
            return {**payload, "active": [loas.serialise(loa) for loa in await loas.active(department_id)]}

        if action in ("accept", "deny"):
            if not manager:
                return JSONResponse({"message": "You cannot answer leave requests."}, status_code=403)
            loa = await loas.decide(document, text(body.get("loa_id")), user_id, action == "accept")
            return {**payload, "loa": loas.serialise(loa)}

        if action == "admin":
            if not manager and target != user_id:
                return JSONResponse({"message": "You cannot manage other members' leave."}, status_code=403)
            loa = await loas.current(department_id, target)
            return {**payload, "loa": loas.serialise(loa) if loa else None, "can_manage": manager}

        if action == "end":
            if not manager and target != user_id:
                return JSONResponse({"message": "You cannot end other members' leave."}, status_code=403)
            loa = await loas.end(document, target, user_id)
            return {**payload, "loa": loas.serialise(loa)}
    except loas.LoaError as error:
        return JSONResponse({**payload, "message": str(error)}, status_code=400)

    return JSONResponse({"message": "Unknown action."}, status_code=400)
