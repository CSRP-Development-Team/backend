import logging
import secrets
import time

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import RedirectResponse

from app import config
from app.core import db
from app.core.auth import CurrentUser, create_session, destroy_session
from app.services import discord

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])


@router.get("/Auth/Discord")
async def discord_login(returnTo: str = Query(default="")) -> RedirectResponse:
    """Entry point the frontend's login form redirects the browser to."""
    if not config.DISCORD_CLIENT_ID or not config.DISCORD_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Discord login is not configured.")

    state = secrets.token_urlsafe(24)
    await db.oauth_states_col().insert_one(
        {"_id": state, "created_at": time.time(), "return_to": returnTo}
    )

    return RedirectResponse(discord.authorize_url(state), status_code=302)


@router.get("/Auth/Discord/Callback")
async def discord_callback(
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
) -> RedirectResponse:
    """Discord sends the browser back here; we mint a session and hand it to the frontend."""
    failure = RedirectResponse(f"{config.FRONTEND_URL}/?error=login", status_code=303)

    if error or not code or not state:
        return failure

    stored = await db.oauth_states_col().find_one_and_delete({"_id": state})
    if not stored:
        logger.warning("Discord callback with an unknown state")
        return failure

    oauth = await discord.exchange_code(code)
    if not oauth or not oauth.get("access_token"):
        return failure

    user = await discord.current_user(oauth["access_token"])
    if not user or not user.get("id"):
        return failure

    token = await create_session(user, oauth)
    return RedirectResponse(f"{config.FRONTEND_URL}/auth?token={token}", status_code=303)


@router.post("/Auth/Logout")
async def logout(user: CurrentUser) -> dict:
    await destroy_session(user.token)
    return {"ok": True}
