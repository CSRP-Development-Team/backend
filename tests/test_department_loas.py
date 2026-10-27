from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import OTHER, USER

DEPARTMENT = "dept1"
SERVER = "222222222222222223"
ROLE = "444444444444444444"
CHANNEL = "555555555555555555"


async def _department(enabled: bool = True) -> dict:
    from app.core import db

    document = {
        "_id": DEPARTMENT,
        "guild_id": SERVER,
        "main_guild_id": "123456789012345678",
        "name": "Speed Unit",
        "loas": {"enabled": enabled, "channel": CHANNEL, "ping_role": "", "role": ROLE, "max_days": 14},
    }
    await db.departments_col().insert_one(document)
    return document


def _bot(posted: tuple[int, dict] = (200, {"channel_id": "1", "message_id": "2"})):
    return patch("app.services.botipc.post", AsyncMock(return_value=posted)), patch(
        "app.services.botipc.notify", AsyncMock()
    )


async def test_request_accept_and_expire(client):
    from app.core.util import now
    from app.services import department_loas as loas

    document = await _department()
    post, notify = _bot()
    with post, notify as notified:
        loa = await loas.request(document, USER, 3 * 86400, "Holiday")
        assert loa["status"] == "pending" and loa["message_id"] == "2"

        with pytest.raises(loas.LoaError):
            await loas.request(document, USER, 86400, "Again")
        with pytest.raises(loas.LoaError):
            await loas.decide(document, loa["_id"], USER, True)

        accepted = await loas.decide(document, loa["_id"], OTHER, True)
        assert accepted["status"] == "accepted" and accepted["started"] is True
        assert notified.await_args.args[1]["add_roles"] == [ROLE]

        assert USER in await loas.on_leave(DEPARTMENT, now() - 3600, now() + 3600)

        from app.core import db

        await db.department_loas_col().update_one({"_id": loa["_id"]}, {"$set": {"ends_at": now() - 1}})
        assert await loas.sweep() == 1
        last = notified.await_args.args[1]
        assert last["event"] == "expired" and last["remove_roles"] == [ROLE]
        assert await loas.current(DEPARTMENT, USER) is None


async def test_later_start_gets_the_role_when_it_begins(client):
    from app.core import db
    from app.core.util import now
    from app.services import department_loas as loas

    document = await _department()
    post, notify = _bot()
    with post, notify as notified:
        loa = await loas.request(document, USER, 86400, "Exams", starts_in=7200)
        accepted = await loas.decide(document, loa["_id"], OTHER, True)
        assert accepted["started"] is False
        assert notified.await_args.args[1]["add_roles"] == []

        await db.department_loas_col().update_one({"_id": loa["_id"]}, {"$set": {"starts_at": now() - 1}})
        assert await loas.sweep() == 1
        last = notified.await_args.args[1]
        assert last["event"] == "start" and last["add_roles"] == [ROLE]


async def test_withdrawn_request_takes_no_role(client):
    from app.services import department_loas as loas

    document = await _department()
    post, notify = _bot()
    with post, notify as notified:
        await loas.request(document, USER, 86400, "Busy")
        ended = await loas.end(document, USER, USER)
        assert ended["status"] == "cancelled"
        assert notified.await_args.args[1]["remove_roles"] == []


async def test_limits_and_a_failed_post(client):
    from app.core import db
    from app.services import department_loas as loas

    document = await _department()
    post, notify = _bot()
    with post, notify:
        with pytest.raises(loas.LoaError):
            await loas.request(document, USER, 15 * 86400, "Too long")
        with pytest.raises(loas.LoaError):
            await loas.request(document, USER, 86400, "  ")

    post, notify = _bot((503, {}))
    with post, notify:
        with pytest.raises(loas.LoaError):
            await loas.request(document, USER, 86400, "Nowhere to post")
    assert await db.department_loas_col().count_documents({}) == 0


async def test_bot_route_checks_permissions(client):
    from app.routers.department_loas import bot_loa
    from app.services import departments

    await _department()
    held = {USER: {"department.view"}, OTHER: {"department.view", "loa.manage"}}
    post, notify = _bot()
    with post, notify, patch.object(
        departments, "department_of_server", AsyncMock(return_value=DEPARTMENT)
    ), patch.object(departments, "access", AsyncMock(side_effect=lambda document, user: held[user])):
        made = await bot_loa({"guild_id": SERVER, "user_id": USER, "action": "request", "seconds": 86400, "reason": "Away"})
        loa_id = made["loa"]["id"]

        refused = await bot_loa({"guild_id": SERVER, "user_id": USER, "action": "accept", "loa_id": loa_id})
        assert refused.status_code == 403
        refused = await bot_loa({"guild_id": SERVER, "user_id": USER, "action": "end", "target_id": OTHER})
        assert refused.status_code == 403

        accepted = await bot_loa({"guild_id": SERVER, "user_id": OTHER, "action": "accept", "loa_id": loa_id})
        assert accepted["loa"]["status"] == "accepted"

        active = await bot_loa({"guild_id": SERVER, "user_id": USER, "action": "active"})
        assert [entry["user_id"] for entry in active["active"]] == [USER]


async def test_bot_route_refuses_when_turned_off(client):
    from app.routers.department_loas import bot_loa
    from app.services import departments

    await _department(enabled=False)
    with patch.object(departments, "department_of_server", AsyncMock(return_value=DEPARTMENT)), patch.object(
        departments, "access", AsyncMock(return_value={"department.view"})
    ):
        refused = await bot_loa({"guild_id": SERVER, "user_id": USER, "action": "view"})
    assert refused.status_code == 400
