"""Deterministic replacements for the outbound Discord/Roblox/PRC calls."""

from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

GUILD = "123456789012345678"
USER = "987654321098765432"

MEMBER = {
    "user": {"id": USER, "username": "tester", "global_name": "Tester", "avatar": "abc"},
    "nick": "Tester",
    "roles": ["333333333333333333"],
}

ROLES = [
    {"id": "333333333333333333", "name": "Management", "color": 5, "position": 10, "permissions": "0"},
    {"id": "222222222222222222", "name": "Admin", "color": 4, "position": 9, "permissions": "0"},
    {"id": "111111111111111112", "name": "Staff", "color": 3, "position": 8, "permissions": "0"},
]

CHANNELS = [{"id": "444444444444444444", "name": "general", "type": 0, "position": 0}]

GUILD_INFO = {
    "id": GUILD,
    "name": "Test Server",
    "icon": "iconhash",
    "banner": "bannerhash",
    "owner_id": "555555555555555555",
    "description": "A test server",
    "approximate_member_count": 42,
}


@contextmanager
def discord_stubs():
    patches = [
        patch("app.services.discord.get_member", AsyncMock(return_value=MEMBER)),
        patch("app.services.discord.get_roles", AsyncMock(return_value=ROLES)),
        patch("app.services.discord.get_channels", AsyncMock(return_value=CHANNELS)),
        patch("app.services.discord.get_guild", AsyncMock(return_value=GUILD_INFO)),
        patch("app.services.discord.get_bot_guild_ids", AsyncMock(return_value=[GUILD])),
        patch(
            "app.services.discord.current_guilds",
            AsyncMock(return_value=(200, [{"id": GUILD, "name": "Test Server", "icon": "iconhash"}])),
        ),
        patch(
            "app.services.discord.get_user",
            AsyncMock(return_value={"id": USER, "username": "tester", "global_name": "Tester", "avatar": "abc"}),
        ),
        patch("app.services.discord.list_members", AsyncMock(return_value=[MEMBER])),
        patch("app.services.discord.search_members", AsyncMock(return_value=[MEMBER])),
        patch("app.services.botipc.notify", AsyncMock(return_value=True)),
        patch("app.services.botipc.post", AsyncMock(return_value=(200, {"ok": True}))),
        patch("app.services.botipc.get", AsyncMock(return_value=(200, {"guilds": 1, "ping": 42}))),
    ]
    for entry in patches:
        entry.start()
    try:
        yield
    finally:
        for entry in patches:
            entry.stop()
