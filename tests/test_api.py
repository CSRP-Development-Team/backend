import pytest

from tests.conftest import GUILD, USER
from tests.discord_stubs import discord_stubs

pytestmark = pytest.mark.asyncio


async def test_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["ok"] is True


async def test_session_requires_authorization(client):
    response = await client.get("/Users/Session")
    assert response.status_code == 401
    assert "message" in response.json()


async def test_session_returns_pascal_case_user(client, auth_headers):
    with discord_stubs():
        response = await client.get("/Users/Session", headers=auth_headers)

    assert response.status_code == 200
    user = response.json()["User"]
    assert user["DiscordID"] == USER
    assert user["Username"] == "Tester"


async def test_guilds_are_filtered_to_bot_guilds(client, auth_headers):
    with discord_stubs():
        response = await client.get("/Users/Guilds", headers=auth_headers)

    assert response.status_code == 200
    guilds = response.json()["Guilds"]
    assert len(guilds) == 1
    assert guilds[0]["ID"] == GUILD
    assert guilds[0]["PermissionLevel"] == 3


async def test_affiliates_allowlist_covers_every_bot_guild(client):
    with discord_stubs():
        response = await client.get("/Users/Affiliates")

    assert response.status_code == 200
    assert [entry["ID"] for entry in response.json()["Affiliates"]] == [GUILD]


async def test_pin_guild_toggles(client, auth_headers):
    with discord_stubs():
        first = await client.post(f"/Users/PinGuild/{GUILD}", headers=auth_headers)
        second = await client.post(f"/Users/PinGuild/{GUILD}", headers=auth_headers)

    assert first.json() == {"pinned": True}
    assert second.json() == {"pinned": False}


async def test_preferences_round_trip(client, auth_headers):
    with discord_stubs():
        defaults = await client.get("/Users/Preferences", headers=auth_headers)
        assert defaults.json()["ModView"] is True

        saved = await client.post(
            "/Users/Preferences",
            headers=auth_headers,
            json={"ModView": False, "CompactMode": True},
        )
        assert saved.status_code == 200

        current = await client.get("/Users/Preferences", headers=auth_headers)

    assert current.json()["ModView"] is False
    assert current.json()["CompactMode"] is True


async def test_permissions_me_reports_level(client, auth_headers):
    with discord_stubs():
        response = await client.get(f"/{GUILD}/permissions/me", headers=auth_headers)

    body = response.json()
    assert body["level"] == 3
    assert body["mode"] == "default"


async def test_permission_catalogue_has_dashboard_and_panel_groups(client, auth_headers):
    with discord_stubs():
        response = await client.get(f"/{GUILD}/permissions/catalogue", headers=auth_headers)

    keys = {group["key"] for group in response.json()["groups"]}
    assert {"dashboard", "panel", "panel.player"} <= keys


async def test_settings_merge_defaults_and_save(client, auth_headers):
    with discord_stubs():
        loaded = await client.get(f"/{GUILD}/GetServerSettings", headers=auth_headers)
        assert loaded.json()["customisation"]["prefix"] == ">"

        saved = await client.patch(
            f"/{GUILD}/SaveServerSettings?section=basic",
            headers=auth_headers,
            json={"customisation": {"prefix": "!"}},
        )
        assert saved.status_code == 200

        again = await client.get(f"/{GUILD}/GetServerSettings", headers=auth_headers)

    assert again.json()["customisation"]["prefix"] == "!"
    # Saving one nested key must not wipe its siblings.
    assert again.json()["staff_management"]["management_role"] == ["333333333333333333"]


async def test_roles_and_channels_are_pascal_case(client, auth_headers):
    with discord_stubs():
        roles = await client.get(f"/{GUILD}/GetServerRoles", headers=auth_headers)
        channels = await client.get(f"/{GUILD}/GetServerChannels", headers=auth_headers)

    assert roles.json()["Roles"][0]["ID"] == "333333333333333333"
    assert channels.json()["Channels"][0]["Name"] == "general"


async def test_shift_lifecycle_and_stream_events(client, auth_headers):
    from app.core.events import broker

    queue = broker.subscribe(GUILD)

    with discord_stubs():
        await client.patch(
            f"/{GUILD}/SaveServerSettings",
            headers=auth_headers,
            json={"shift_types": {"types": [{"name": "Default"}]}},
        )

        started = await client.post(
            f"/{GUILD}/StartShift", headers=auth_headers, json={"type": "Default"}
        )
        assert started.status_code == 200
        shift_id = started.json()["ID"]

        active = await client.get(f"/{GUILD}/CheckUserActiveShift", headers=auth_headers)
        assert active.json()["Active"] is True
        assert active.json()["Shift"]["ID"] == shift_id

        paused = await client.post(f"/{GUILD}/ToggleBreak?ID={shift_id}", headers=auth_headers)
        assert paused.json()["state"] == "paused"

        resumed = await client.post(f"/{GUILD}/ToggleBreak?ID={shift_id}", headers=auth_headers)
        assert resumed.json()["state"] == "resumed"

        ended = await client.post(f"/{GUILD}/EndShift?ID={shift_id}", headers=auth_headers)
        assert ended.status_code == 200

        after = await client.get(f"/{GUILD}/CheckUserActiveShift", headers=auth_headers)

    assert after.json()["Active"] is False

    actions = []
    while not queue.empty():
        import json

        actions.append(json.loads(queue.get_nowait())["action"])
    assert "startShift" in actions and "endShift" in actions
    broker.unsubscribe(GUILD, queue)


async def test_second_shift_is_rejected(client, auth_headers):
    with discord_stubs():
        await client.post(f"/{GUILD}/StartShift", headers=auth_headers, json={"type": "Default"})
        duplicate = await client.post(
            f"/{GUILD}/StartShift", headers=auth_headers, json={"type": "Default"}
        )

    assert duplicate.status_code == 409


async def test_moderation_crud(client, auth_headers):
    with discord_stubs():
        created = await client.post(
            f"/{GUILD}/CreateModeration",
            headers=auth_headers,
            json={"UserID": "1234", "Username": "Player", "Type": "Warning", "Reason": "Spam"},
        )
        assert created.status_code == 200
        moderation_id = created.json()["ID"]

        listed = await client.get(f"/{GUILD}/GetModerations?WithTotal=1", headers=auth_headers)
        body = listed.json()
        assert body["Total"] == 1
        assert body["Moderations"][0]["Username"] == "Player"
        assert body["Moderations"][0]["Type"] == "Warning"

        updated = await client.patch(
            f"/{GUILD}/UpdatePunishment?ID={moderation_id}",
            headers=auth_headers,
            json={"Reason": "Edited", "Type": "Ban"},
        )
        assert updated.status_code == 200

        filtered = await client.get(f"/{GUILD}/GetModerations?TypeFilter=Ban", headers=auth_headers)
        assert filtered.json()["Moderations"][0]["Reason"] == "Edited"

        deleted = await client.delete(
            f"/{GUILD}/DeletePunishment?ID={moderation_id}", headers=auth_headers
        )
        assert deleted.status_code == 200

        empty = await client.get(f"/{GUILD}/GetModerations", headers=auth_headers)

    assert empty.json()["Moderations"] == []


async def test_moderation_requires_a_reason(client, auth_headers):
    with discord_stubs():
        response = await client.post(
            f"/{GUILD}/CreateModeration",
            headers=auth_headers,
            json={"UserID": "1", "Username": "Player", "Type": "Warning", "Reason": ""},
        )

    assert response.status_code == 400
    assert response.json()["message"] == "A reason is required."


async def test_infraction_lifecycle(client, auth_headers):
    with discord_stubs():
        created = await client.post(
            f"/{GUILD}/CreateInfraction",
            headers=auth_headers,
            json={"user_id": USER, "username": "Tester", "type": "Warning", "reason": "Inactive"},
        )
        assert created.status_code == 200
        infraction_id = created.json()["id"]

        listed = await client.get(f"/{GUILD}/Infractions", headers=auth_headers)
        assert listed.json()["data"][0]["id"] == infraction_id
        assert listed.json()["data"][0]["issuer_username"] == "Tester"

        mine = await client.get(f"/{GUILD}/{USER}/Infractions", headers=auth_headers)
        assert len(mine.json()["infractions"]) == 1

        revoked = await client.patch(
            f"/{GUILD}/Infractions/{infraction_id}/Revoke", headers=auth_headers
        )
        assert revoked.status_code == 200

        after = await client.get(f"/{GUILD}/Infractions", headers=auth_headers)
        assert after.json()["data"][0]["revoked"] is True

        deleted = await client.delete(
            f"/{GUILD}/Infractions/{infraction_id}", headers=auth_headers
        )
        assert deleted.status_code == 200

        empty = await client.get(f"/{GUILD}/Infractions", headers=auth_headers)

    assert empty.json()["data"] == []


async def test_loa_request_and_review(client, auth_headers):
    import time

    with discord_stubs():
        created = await client.post(
            f"/{GUILD}/StartUserLOA",
            headers=auth_headers,
            json={"expiry": str(int(time.time()) + 86_400), "reason": "Exams"},
        )
        assert created.status_code == 200
        loa_id = created.json()["ID"]

        mine = await client.get(f"/{GUILD}/GetUserLOAs", headers=auth_headers)
        assert mine.json()["LOAs"][0]["Reason"] == "Exams"
        # The frontend parses the start time out of the third ID segment.
        assert loa_id.split("_")[2].isdigit()

        accepted = await client.post(f"/{GUILD}/{loa_id}/AcceptLOA", headers=auth_headers)
        assert accepted.status_code == 200

        listed = await client.get(f"/{GUILD}/GetServerLOAs", headers=auth_headers)

    assert listed.json()["LOAs"][0]["Accepted"] is True


async def test_loa_rejects_past_expiry(client, auth_headers):
    with discord_stubs():
        response = await client.post(
            f"/{GUILD}/StartUserLOA", headers=auth_headers, json={"expiry": "1", "reason": "Nope"}
        )

    assert response.status_code == 400


async def test_application_flow(client, auth_headers):
    with discord_stubs():
        created = await client.post(
            f"/{GUILD}/CreateApplication",
            headers=auth_headers,
            json={"title": "Moderator", "description": "Apply here"},
        )
        application_id = created.json()["id"]

        await client.patch(
            f"/{GUILD}/{application_id}/SaveApplication",
            headers=auth_headers,
            json={
                "acceptingResponses": True,
                "questions": [{"id": "q1", "type": "multiple_choice", "title": "Pick"}],
                "scoring": {
                    "enabled": True,
                    "minimumPoints": 1,
                    "defaultPoints": 1,
                    "questions": {"q1": {"points": 5, "correct": ["yes"]}},
                },
            },
        )

        submitted = await client.post(
            f"/{GUILD}/{application_id}/SubmitResponse",
            headers=auth_headers,
            json={"answers": {"q1": "yes"}},
        )
        assert submitted.status_code == 200
        response_id = submitted.json()["responseID"]

        responses = await client.get(
            f"/{GUILD}/{application_id}/GetAllResponses", headers=auth_headers
        )
        entry = responses.json()["responses"][0]
        assert entry["responseID"] == response_id
        # Auto-grading marked the correct choice.
        assert entry["responses"]["score"]["total"] == 5
        assert entry["responses"]["score"]["passed"] is True

        approved = await client.post(
            f"/{GUILD}/{response_id}/ApproveApplication",
            headers=auth_headers,
            json={"reason": "Welcome", "staged": False},
        )
        assert approved.status_code == 200

        reviewed = await client.get(
            f"/{GUILD}/{application_id}/GetAllResponses", headers=auth_headers
        )

    assert reviewed.json()["responses"][0]["reviewStatus"] == "approved"


async def test_closed_application_rejects_submissions(client, auth_headers):
    with discord_stubs():
        created = await client.post(
            f"/{GUILD}/CreateApplication", headers=auth_headers, json={"title": "Closed"}
        )
        application_id = created.json()["id"]

        response = await client.post(
            f"/{GUILD}/{application_id}/SubmitResponse", headers=auth_headers, json={"answers": {}}
        )

    assert response.status_code == 409


async def test_audit_log_records_settings_changes(client, auth_headers):
    with discord_stubs():
        await client.patch(
            f"/{GUILD}/SaveServerSettings?section=basic",
            headers=auth_headers,
            json={"customisation": {"prefix": "?"}},
        )
        response = await client.get(f"/{GUILD}/GetGuildAuditLogs", headers=auth_headers)

    body = response.json()
    assert body["total"] >= 1
    assert body["logs"][0]["access_level"] == "Management"
    assert body["logs"][0]["username"] == "Tester"


async def test_documentation_types_crud(client, auth_headers):
    with discord_stubs():
        created = await client.post(
            f"/{GUILD}/CreateDocumentationType",
            headers=auth_headers,
            json={"name": "Rules", "url": "https://example.com/rules", "punishmentLevel": 1},
        )
        assert created.status_code == 200
        entry_id = created.json()["documentation_type"]["id"]

        listed = await client.get(f"/{GUILD}/GetDocumentationTypes", headers=auth_headers)
        assert listed.json()["documentation_types"][0]["name"] == "Rules"

        edited = await client.patch(
            f"/{GUILD}/{entry_id}/EditDocumentationType",
            headers=auth_headers,
            json={"name": "Server Rules", "url": "https://example.com/rules", "punishmentLevel": 2},
        )
        assert edited.status_code == 200

        deleted = await client.delete(
            f"/{GUILD}/{entry_id}/DeleteDocumentationType", headers=auth_headers
        )
        assert deleted.status_code == 200

        empty = await client.get(f"/{GUILD}/GetDocumentationTypes", headers=auth_headers)

    assert empty.json()["documentation_types"] == []


async def test_documentation_rejects_plain_http(client, auth_headers):
    with discord_stubs():
        response = await client.post(
            f"/{GUILD}/CreateDocumentationType",
            headers=auth_headers,
            json={"name": "Bad", "url": "http://example.com"},
        )

    assert response.status_code == 400


async def test_punishment_presets_reject_duplicates(client, auth_headers):
    with discord_stubs():
        first = await client.post(
            f"/{GUILD}/SetServerPunishmentPreset",
            headers=auth_headers,
            json={"name": "RDM", "result": "Ban", "type": "Ban", "permissionLevel": 2},
        )
        assert first.status_code == 200

        duplicate = await client.post(
            f"/{GUILD}/SetServerPunishmentPreset",
            headers=auth_headers,
            json={"name": "RDM", "result": "Ban", "type": "Ban", "permissionLevel": 2},
        )
        assert duplicate.status_code == 409

        listed = await client.get(f"/{GUILD}/GetServerPunishmentPresets", headers=auth_headers)

    assert len(listed.json()["presets"]) == 1


async def test_custom_permissions_grant_access_without_level(client, auth_headers):
    """A custom role grants a dashboard section even at permission level 0."""
    from app.core import db, permissions
    from app.services import discord as discord_service
    from unittest.mock import AsyncMock, patch

    await db.permissions_col().insert_one(
        {
            "_id": GUILD,
            "mode": "custom",
            "roles": [
                {
                    "id": "r1",
                    "name": "Reviewer",
                    "discord_role_ids": ["999999999999999999"],
                    "permissions": {"dashboard.loa.view": True},
                }
            ],
        }
    )
    permissions.forget_custom(GUILD)
    permissions.forget_level(GUILD, USER)

    member = {"user": {"id": USER, "username": "tester"}, "nick": "", "roles": ["999999999999999999"]}

    with discord_stubs():
        with patch("app.services.discord.get_member", AsyncMock(return_value=member)):
            with patch("app.services.discord.get_guild", AsyncMock(return_value={"id": GUILD, "owner_id": "555555555555555555"})):
                response = await client.get(f"/{GUILD}/permissions/me", headers=auth_headers)

    body = response.json()
    assert body["level"] == 0
    assert body["mode"] == "custom"
    assert body["permissions"] == {"dashboard.loa.view": True}


async def test_non_member_is_denied(client, auth_headers):
    from unittest.mock import AsyncMock, patch

    with discord_stubs():
        with patch("app.services.discord.get_member", AsyncMock(return_value=None)):
            with patch("app.services.discord.get_guild", AsyncMock(return_value={"id": GUILD, "owner_id": "555555555555555555"})):
                response = await client.get(f"/{GUILD}/GetServerSettings", headers=auth_headers)

    assert response.status_code == 403


async def test_internal_sync_requires_static_token(client):
    response = await client.post(f"/{GUILD}/SyncStartShift?ID=1")
    assert response.status_code == 401


async def test_internal_sync_publishes_to_stream(client, monkeypatch):
    import json

    from app import config
    from app.core.events import broker

    monkeypatch.setattr(config, "PANEL_STATIC_AUTH", "secret")

    queue = broker.subscribe(GUILD)
    response = await client.post(
        f"/{GUILD}/SyncCreatePunishment?ID=abc", headers={"X-Static-Token": "secret"}
    )

    assert response.status_code == 200
    frame = json.loads(queue.get_nowait())
    assert frame["action"] == "createModeration"
    assert frame["data"]["id"] == "abc"
    broker.unsubscribe(GUILD, queue)


async def test_erlc_reports_missing_key_clearly(client, auth_headers):
    with discord_stubs():
        response = await client.get(f"/{GUILD}/GetGroupedERLCData", headers=auth_headers)

    # No server key stored, so the panel shows "not connected" rather than an error.
    assert response.status_code == 400
    assert "server key" in response.json()["message"].lower()


async def test_erlc_grouped_splits_player_strings(client, auth_headers):
    from unittest.mock import AsyncMock, patch

    from app.core import db

    await db.server_keys_col().insert_one({"_id": int(GUILD), "key": "server-key"})

    server = {
        "Name": "Test ER:LC",
        "OwnerId": 1,
        "CoOwnerIds": [2],
        "CurrentPlayers": 1,
        "MaxPlayers": 40,
        "JoinKey": "joinkey",
        "AccVerifiedReq": "Disabled",
        "TeamBalance": True,
    }

    with discord_stubs():
        with patch("app.services.prc.server_status", AsyncMock(return_value=(200, server))):
            with patch(
                "app.services.prc.players",
                AsyncMock(return_value=(200, [{"Player": "Bob:99", "Team": "Police", "Permission": "Normal"}])),
            ):
                with patch(
                    "app.services.prc.join_logs",
                    AsyncMock(return_value=(200, [{"Player": "Bob:99", "Join": True, "Timestamp": 10}])),
                ):
                    with patch("app.services.prc.vehicles", AsyncMock(return_value=(200, []))):
                        with patch("app.services.prc.queue", AsyncMock(return_value=(200, [7]))):
                            response = await client.get(
                                f"/{GUILD}/GetGroupedERLCData", headers=auth_headers
                            )

    body = response.json()
    assert body["Players"][0] == {
        "Name": "Bob",
        "ID": "99",
        "Team": "Police",
        "Permission": "Normal",
        "Callsign": "",
    }
    assert body["JoinLogs"][0]["ID"] == "99"
    assert body["QueueCount"] == 1
    assert body["OwnerId"] == "1"


async def test_stats_aggregate_shifts_and_moderations(client, auth_headers):
    import time

    from app.core import db

    now = int(time.time())
    await db.shifts_col().insert_many(
        [
            {
                "_id": "s1",
                "UserID": int(USER),
                "Guild": int(GUILD),
                "Type": "Default",
                "StartEpoch": now - 3600,
                "EndEpoch": now - 1800,
                "Breaks": [],
                "AddedTime": 0,
                "RemovedTime": 0,
            }
        ]
    )
    await db.punishments_col().insert_one(
        {
            "_id": "p1",
            "ModeratorID": int(USER),
            "Guild": int(GUILD),
            "Type": "Warning",
            "Epoch": now - 600,
            "Username": "Player",
        }
    )

    with discord_stubs():
        response = await client.get("/Users/Stats?days=30", headers=auth_headers)

    body = response.json()
    assert body["shifts"] == 1
    assert body["on_duty_seconds"] == 1800
    assert body["longest_shift"] == 1800
    assert body["moderations"] == 1
    assert body["moderations_by_type"] == {"Warning": 1}
    assert body["guilds"] == 1


async def test_notifications_read_and_clear(client, auth_headers):
    from app.core import db

    await db.notifications_col().insert_one(
        {
            "_id": "n1",
            "id": "n1",
            "discordId": USER,
            "content": "Hello",
            "type": "info",
            "time": "2026-01-01T00:00:00Z",
            "read": False,
        }
    )

    with discord_stubs():
        listed = await client.get("/Users/Notifications", headers=auth_headers)
        assert listed.json()["notifications"][0]["read"] is False

        await client.put("/Users/Notifications/n1/Read", headers=auth_headers)
        after = await client.get("/Users/Notifications", headers=auth_headers)
        assert after.json()["notifications"][0]["read"] is True

        await client.delete("/Users/Notifications/All", headers=auth_headers)
        cleared = await client.get("/Users/Notifications", headers=auth_headers)

    assert cleared.json()["notifications"] == []


async def test_logout_invalidates_the_session(client, auth_headers):
    with discord_stubs():
        assert (await client.get("/Users/Session", headers=auth_headers)).status_code == 200
        assert (await client.post("/Auth/Logout", headers=auth_headers)).status_code == 200
        after = await client.get("/Users/Session", headers=auth_headers)

    assert after.status_code == 401


async def test_public_overview_reads_dashboard_settings(client, auth_headers):
    """The public server page and the dashboard must agree on one source."""
    with discord_stubs():
        await client.patch(
            f"/{GUILD}/SaveServerSettings?section=server-overview",
            headers=auth_headers,
            json={"server_overview": {"enabled": True, "tagline": "Join us", "panels": {"teams": False}}},
        )

        public = await client.get(f"/{GUILD}/GetServerOverview")
        listed = await client.get("/Overview/PublicGuilds")

    body = public.json()
    assert public.status_code == 200
    assert body["tagline"] == "Join us"
    assert body["panels"]["teams"] is False
    # Unset panels keep their defaults.
    assert body["panels"]["players"] is True
    assert GUILD in listed.json()["guilds"]


async def test_public_overview_needs_no_session(client):
    response = await client.get(f"/{GUILD}/GetServerOverview")
    assert response.status_code == 200
    assert response.json()["enabled"] is True


async def test_live_data_is_public_when_the_overview_is_enabled(client, auth_headers):
    from unittest.mock import AsyncMock, patch

    from app.core import db
    from app.services import erlc as erlc_service

    await db.server_keys_col().insert_one({"_id": int(GUILD), "key": "server-key"})
    server = {
        "Name": "Public ER:LC",
        "OwnerId": 1,
        "CoOwnerIds": [],
        "CurrentPlayers": 0,
        "MaxPlayers": 40,
        "JoinKey": "joinkey",
    }

    with discord_stubs():
        await client.patch(
            f"/{GUILD}/SaveServerSettings?section=server-overview",
            headers=auth_headers,
            json={"server_overview": {"enabled": True}},
        )

        erlc_service._grouped.clear()
        with patch("app.services.prc.server_status", AsyncMock(return_value=(200, server))):
            with patch("app.services.prc.players", AsyncMock(return_value=(200, []))):
                with patch("app.services.prc.join_logs", AsyncMock(return_value=(200, []))):
                    with patch("app.services.prc.vehicles", AsyncMock(return_value=(200, []))):
                        with patch("app.services.prc.queue", AsyncMock(return_value=(200, []))):
                            # No Authorization header at all.
                            response = await client.get(f"/{GUILD}/GetGroupedERLCData")

    assert response.status_code == 200
    assert response.json()["Name"] == "Public ER:LC"


async def test_live_data_is_hidden_when_the_overview_is_off(client, auth_headers):
    with discord_stubs():
        await client.patch(
            f"/{GUILD}/SaveServerSettings?section=server-overview",
            headers=auth_headers,
            json={"server_overview": {"enabled": False}},
        )
        response = await client.get(f"/{GUILD}/GetGroupedERLCData")

    assert response.status_code == 403


async def test_manage_guild_grants_management_like_the_bot(client, auth_headers):
    """erm.py's management_check grants on manage_guild, so the panel must too."""
    from unittest.mock import AsyncMock, patch

    from app.core import permissions

    member = {"user": {"id": USER, "username": "tester"}, "nick": "", "roles": ["777777777777777777"]}
    roles = [{"id": "777777777777777777", "name": "Mods", "permissions": str(1 << 5)}]

    permissions.forget_level(GUILD, USER)

    with discord_stubs():
        with patch("app.services.discord.get_member", AsyncMock(return_value=member)):
            with patch("app.services.discord.get_roles", AsyncMock(return_value=roles)):
                with patch(
                    "app.services.discord.get_guild",
                    AsyncMock(return_value={"id": GUILD, "owner_id": "555555555555555555"}),
                ):
                    response = await client.get(f"/{GUILD}/permissions/me", headers=auth_headers)

    assert response.json()["level"] == 3


async def test_plain_role_grants_nothing(client, auth_headers):
    from unittest.mock import AsyncMock, patch

    from app.core import permissions

    member = {"user": {"id": USER, "username": "tester"}, "nick": "", "roles": ["888888888888888888"]}
    roles = [{"id": "888888888888888888", "name": "Member", "permissions": "0"}]

    permissions.forget_level(GUILD, USER)

    with discord_stubs():
        with patch("app.services.discord.get_member", AsyncMock(return_value=member)):
            with patch("app.services.discord.get_roles", AsyncMock(return_value=roles)):
                with patch(
                    "app.services.discord.get_guild",
                    AsyncMock(return_value={"id": GUILD, "owner_id": "555555555555555555"}),
                ):
                    response = await client.get(f"/{GUILD}/GetServerSettings", headers=auth_headers)

    assert response.status_code == 403


async def test_bot_guild_list_is_cached_and_survives_rate_limits(client):
    """One Discord call should serve every consumer, and a 429 must not empty it."""
    from unittest.mock import AsyncMock, patch

    from app.services import discord as discord_service

    discord_service._bot_guilds.clear()
    calls = {"n": 0}

    async def page(path, **kwargs):
        calls["n"] += 1
        return [{"id": GUILD, "name": "Test Server"}]

    with patch("app.services.discord._get", side_effect=page):
        first = await discord_service.get_bot_guild_ids()
        second = await discord_service.get_bot_guild_ids()

    assert first == second == [GUILD]
    assert calls["n"] == 1

    # Expire the entry, then fail the refresh: the previous list must survive.
    discord_service._bot_guilds.set("all", [GUILD], ttl=-1)
    with patch("app.services.discord._get", AsyncMock(return_value=None)):
        assert await discord_service.get_bot_guild_ids() == [GUILD]
