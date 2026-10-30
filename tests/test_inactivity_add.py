from unittest.mock import AsyncMock, patch

from tests.conftest import GUILD, OTHER, USER
from tests.discord_stubs import discord_stubs

SETTINGS = {"inactivity_notices": {"enabled": True, "warning_points": 1, "strike_points": 2, "termination_points": 3}}


def _setup(target_level: int):
    from app.core import permissions
    from app.services import settings as settings_service

    return (
        patch.object(settings_service, "load", AsyncMock(return_value=SETTINGS)),
        patch.object(permissions, "level_for", AsyncMock(return_value=target_level)),
    )


async def test_adding_points_moves_the_tier_and_announces(client):
    from app.core import db, permissions
    from app.services import inactivity

    load, level = _setup(0)
    with discord_stubs(), load, level, patch("app.services.botipc.post", AsyncMock(return_value=(200, {}))) as posted:
        notice, refusal = await inactivity.add(GUILD, OTHER, 2, "Missed two events", USER, "Boss", permissions.ADMINISTRATOR)
        assert refusal == ""
        assert notice["points"] == 2 and notice["tier"] == "strike" and notice["added"] == 2

        sent = posted.await_args.args[1]["notices"][0]
        assert sent["added"] == 2 and sent["reason"] == "Missed two events" and sent["added_by_username"] == "Boss"

        stored = await db.activity_points_col().find({"user_id": OTHER}).to_list(None)
        assert len(stored) == 2 and all(point["added_by_username"] == "Boss" for point in stored)

        missing, why = await inactivity.add(GUILD, OTHER, 1, "  ", USER, "Boss", permissions.ADMINISTRATOR)
        assert missing is None and "reason" in why
        missing, why = await inactivity.add(GUILD, OTHER, 11, "Too many", USER, "Boss", permissions.ADMINISTRATOR)
        assert missing is None


async def test_points_that_would_terminate_need_the_right_to_terminate(client):
    from app.core import db, permissions
    from app.services import inactivity

    load, level = _setup(permissions.ADMINISTRATOR)
    with discord_stubs(), load, level:
        notice, refusal = await inactivity.add(GUILD, OTHER, 3, "Gone", USER, "Admin", permissions.ADMINISTRATOR)
        assert notice is None and "management" in refusal.lower()
        assert await db.activity_points_col().count_documents({}) == 0

        notice, refusal = await inactivity.add(GUILD, OTHER, 3, "Gone", USER, "Owner", permissions.MANAGEMENT)
        assert notice and notice["tier"] == "termination"
        assert await db.inactivity_terminations_col().count_documents({"user_id": OTHER}) == 1
