import asyncio
import logging

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.core import permissions
from app.core.auth import lookup
from app.core.events import broker
from app.core.util import is_snowflake

logger = logging.getLogger(__name__)

router = APIRouter(tags=["stream"])

KEEPALIVE_SECONDS = 25


@router.get("/sse/{guild_id}")
async def panel_stream(request: Request, guild_id: str = Path(), token: str = Query(default="")):
    """Live panel feed.

    The frontend keeps one upstream connection per guild and re-fetches the
    sections named by each frame, so the token arrives as a query parameter
    rather than a header.
    """
    if not is_snowflake(guild_id):
        return JSONResponse({"message": "Unknown server."}, status_code=404)

    document = await lookup(token)
    if not document:
        return JSONResponse({"message": "Invalid or expired session."}, status_code=401)

    resolved = await permissions.resolve(guild_id, str(document.get("discord_id", "")))
    if resolved["level"] <= 0 and not resolved["permissions"]:
        return JSONResponse({"message": "You do not have access to that server."}, status_code=403)

    queue = broker.subscribe(guild_id)

    async def frames():
        try:
            yield 'data: {"action": "connected", "data": null}\n\n'

            while True:
                if await request.is_disconnected():
                    break

                try:
                    frame = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue

                yield f"data: {frame}\n\n"
        finally:
            broker.unsubscribe(guild_id, queue)

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
