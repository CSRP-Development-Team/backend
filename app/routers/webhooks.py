"""Inbound PRC webhook.

`/GenerateWebhookToken` hands a token to the dashboard, which shows the URL to
paste into the ER:LC server settings. Anything ER:LC posts here is stored as a
log entry and raised on the panel's live feed.
"""

import logging

from fastapi import APIRouter, Body, Path
from fastapi.responses import JSONResponse

from app.core import db
from app.core.events import broker
from app.core.util import new_id, now

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webhooks"])


@router.post("/webhook/prc/{token}")
async def prc_webhook(token: str = Path(), body: dict = Body(default_factory=dict)):
    if not db.available():
        return JSONResponse({"message": "Not configured."}, status_code=503)

    document = await db.webhook_tokens_col().find_one({"token": token})
    if not document:
        return JSONResponse({"message": "Unknown webhook token."}, status_code=404)

    guild_id = str(document.get("guild_id", ""))

    await db.saved_logs_col().update_one(
        {"guild_id": int(guild_id), "source": "prc-webhook"},
        {
            "$push": {
                "logs": {
                    "id": new_id(),
                    "timestamp": now(),
                    "username": str(body.get("username") or body.get("Player") or "Unknown"),
                    "command": str(body.get("command") or body.get("Command") or ""),
                    "is_automated": body.get("is_automated") is True,
                }
            }
        },
        upsert=True,
    )

    broker.publish(guild_id, "commandLogged", {"command": body.get("command")})
    return {"ok": True}
