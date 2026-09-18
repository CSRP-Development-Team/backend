import asyncio
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

GUILD = "123456789012345678"
USER = "987654321098765432"
OTHER = "111111111111111111"


@pytest_asyncio.fixture
async def client():
    """The app wired to an in-memory Mongo and stubbed Discord/PRC clients."""
    from mongomock_motor import AsyncMongoMockClient

    import app.core.db as db_module

    mock_client = AsyncMongoMockClient()
    db_module._client = mock_client

    # Reset every module level cache so tests never leak into each other.
    from app.core import auth, permissions
    from app.services import erlc, prc, scanner, settings as settings_service
    from app.routers import users as users_router

    auth._sessions.clear()
    permissions._levels.clear()
    permissions._custom.clear()
    settings_service._cache.clear()
    erlc._grouped.clear()
    prc.reset_state()
    scanner.reset_state()
    users_router._guilds.clear()
    users_router._affiliates.clear()

    import httpx
    from app.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http

    db_module._client = None


@pytest_asyncio.fixture
async def session_token(client):
    """A logged in management-level session in GUILD."""
    from app.core import db
    from app.core.auth import create_session

    token = await create_session(
        {"id": USER, "username": "tester", "global_name": "Tester", "avatar": "abc"},
        {"access_token": "access", "refresh_token": "refresh"},
    )

    await db.settings_col().insert_one(
        {
            "_id": int(GUILD),
            "staff_management": {"role": ["111111111111111112"], "admin_role": ["222222222222222222"], "management_role": ["333333333333333333"]},
        }
    )
    return token


@pytest.fixture
def auth_headers(session_token):
    return {"Authorization": session_token}
