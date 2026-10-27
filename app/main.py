import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import config
from app.core import db
from app.routers import (
    analytics,
    applications,
    audit,
    auth,
    department_deployments,
    department_live,
    department_loas,
    department_records,
    department_shifts,
    departments,
    discord_routes,
    erlc,
    files,
    internal,
    loa,
    moderations,
    notifications,
    overview,
    panel,
    roblox_routes,
    sessions,
    settings,
    staff,
    status,
    stream,
    users,
    waves,
    webhooks,
    whitelabel,
)
from app.services import scanner, scheduler
from app.services.http import close_all

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)-8s %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.connect()
    indexes = asyncio.ensure_future(db.ensure_indexes())

    if not config.DISCORD_BOT_TOKEN:
        logger.warning("DISCORD_BOT_TOKEN is not set, Discord backed routes will return empty data")
    if not config.BOT_API_TOKEN:
        logger.warning("BOT_API_TOKEN is not set, actions needing the bot will fail cleanly")

    scheduler.start()
    scanner.start()

    yield

    await scanner.stop()
    await scheduler.stop()
    indexes.cancel()
    await close_all()
    db.close()


app = FastAPI(
    title="ERM Panel Backend",
    description="Private backend for the ERM SvelteKit frontend and the CSRPModeration bot.",
    version="1.0.0",
    lifespan=lifespan,
)

if config.CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(_: Request, exc: StarletteHTTPException):
    """The frontend reads `body.message`, so errors always carry that key."""
    detail = exc.detail
    if isinstance(detail, dict):
        return JSONResponse(detail, status_code=exc.status_code)
    return JSONResponse({"message": str(detail)}, status_code=exc.status_code)


@app.exception_handler(PyMongoError)
async def mongo_exception_handler(request: Request, exc: PyMongoError):
    """A database outage degrades to 503 rather than a 500 or a bogus 401.

    The frontend revokes the user's session on 401, so it matters that an
    unreachable database never looks like an expired login.
    """
    logger.warning("MongoDB error on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        {"message": "The database is unavailable right now, try again shortly."},
        status_code=503,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_: Request, exc: RequestValidationError):
    return JSONResponse({"message": "That request could not be read.", "errors": exc.errors()}, status_code=400)


@app.get("/", tags=["meta"])
async def root() -> dict:
    return {"service": "erm-panel-backend", "ok": True}


@app.get("/health", tags=["meta"])
async def health() -> dict:
    return {"ok": True, "database": db.available(), "discord": bool(config.DISCORD_BOT_TOKEN)}


# Route order matters: every literal prefix has to be registered before the
# `/{guild_id}/...` routers, otherwise a guild-shaped pattern would swallow
# paths like `/Users/PinGuild/123`.
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(notifications.router)
app.include_router(whitelabel.router)
app.include_router(status.router)
app.include_router(roblox_routes.router)
app.include_router(files.router)
app.include_router(stream.router)
app.include_router(webhooks.router)
app.include_router(internal.router)
app.include_router(overview.router)

# Guild scoped routers. Literal second segments (`/Infractions/{id}`) come
# before the ones whose second segment is a parameter (`/{user_id}/...`).
app.include_router(discord_routes.router)
app.include_router(settings.router)
app.include_router(erlc.router)
app.include_router(moderations.router)
app.include_router(sessions.router)
app.include_router(panel.router)
app.include_router(staff.router)
app.include_router(waves.router)
app.include_router(analytics.router)
app.include_router(audit.router)
app.include_router(loa.router)
app.include_router(applications.router)
app.include_router(departments.router)
app.include_router(department_shifts.router)
app.include_router(department_shifts.internal)
app.include_router(department_records.router)
app.include_router(department_records.internal)
app.include_router(department_deployments.router)
app.include_router(department_deployments.internal)
app.include_router(department_live.router)
app.include_router(department_loas.internal)
