from unittest.mock import AsyncMock, patch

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


async def test_expired_discord_token_is_refreshed(client, auth_headers):
    listed = [{"id": GUILD, "name": "Test Server", "icon": ""}]
    guilds = AsyncMock(side_effect=[(401, None), (200, listed)])
    renewed = AsyncMock(return_value={"access_token": "fresh", "refresh_token": "next"})

    with discord_stubs(), patch("app.services.discord.current_guilds", guilds), patch(
        "app.services.discord.refresh_token", renewed
    ):
        response = await client.get("/Users/ForceGuilds", headers=auth_headers)

    assert response.status_code == 200
    assert [entry["ID"] for entry in response.json()["Guilds"]] == [GUILD]
    renewed.assert_awaited_once_with("refresh")
    assert guilds.await_args_list[-1].args == ("fresh",)


async def test_refused_refresh_asks_to_sign_in_again(client, auth_headers):
    with discord_stubs(), patch(
        "app.services.discord.current_guilds", AsyncMock(return_value=(401, None))
    ), patch("app.services.discord.refresh_token", AsyncMock(return_value=None)):
        response = await client.get("/Users/ForceGuilds", headers=auth_headers)

    assert response.status_code == 401


async def test_discord_failure_is_not_cached_as_no_servers(client, auth_headers):
    with discord_stubs(), patch(
        "app.services.discord.current_guilds", AsyncMock(return_value=(503, None))
    ):
        failed = await client.get("/Users/Guilds", headers=auth_headers)

    with discord_stubs():
        recovered = await client.get("/Users/Guilds", headers=auth_headers)

    assert failed.status_code == 502
    assert [entry["ID"] for entry in recovered.json()["Guilds"]] == [GUILD]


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
        await client.post(
            f"/{GUILD}/{response_id}/AddComment", headers=auth_headers, json={"content": "Good answers"}
        )
        history = await client.get(f"/{GUILD}/ApplicationHistory", headers=auth_headers)

    assert reviewed.json()["responses"][0]["reviewStatus"] == "approved"
    past = history.json()["responses"][0]
    assert past["applicationID"] == application_id and past["reason"] == "Welcome"
    assert past["reviewedBy"]["discordID"] and past["reviewedAt"]
    assert past["comments"][0]["content"] == "Good answers"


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

    # One flagged `/server` call now carries every section.
    server = {
        **server,
        "Players": [
            {
                "Player": "Bob:99",
                "Team": "Police",
                "Permission": "Normal",
                "WantedStars": 2,
                "Location": {
                    "LocationX": -120.5,
                    "LocationZ": 40.25,
                    "PostalCode": "412",
                    "StreetName": "Postal Road",
                    "BuildingNumber": "7",
                },
            }
        ],
        "JoinLogs": [{"Player": "Bob:99", "Join": True, "Timestamp": 10}],
        "Vehicles": [],
        "Queue": [7],
    }

    with discord_stubs():
        with patch("app.services.prc.snapshot", AsyncMock(return_value=(200, server))):
            response = await client.get(f"/{GUILD}/GetGroupedERLCData", headers=auth_headers)

    body = response.json()
    assert body["Players"][0] == {
        "Name": "Bob",
        "ID": "99",
        "Team": "Police",
        "Permission": "Normal",
        "Callsign": "",
        "WantedStars": 2,
        "Location": {
            "X": -120.5,
            "Z": 40.25,
            "Postal": "412",
            "Street": "Postal Road",
            "Building": "7",
        },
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
        with patch("app.services.prc.snapshot", AsyncMock(return_value=(200, server))):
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


async def test_todo_feed_moves_answered_staff_calls_to_done(client, auth_headers):
    """A staff call sits in `open` until someone answers, then names them."""
    with discord_stubs():
        created = await client.post(
            f"/{GUILD}/RequestAssistance", headers=auth_headers, json={"reason": "Need backup"}
        )
        assert created.status_code == 200
        request_id = created.json()["id"]

        before = await client.get(f"/{GUILD}/GetTodo", headers=auth_headers)
        assert [entry["id"] for entry in before.json()["open"]] == [request_id]
        assert before.json()["done"] == []

        acked = await client.post(
            f"/{GUILD}/AckStaffRequest/{request_id}", headers=auth_headers
        )
        assert acked.status_code == 200

        after = await client.get(f"/{GUILD}/GetTodo", headers=auth_headers)

    body = after.json()
    assert body["open"] == []
    assert len(body["done"]) == 1
    assert body["done"][0]["resolution"]["by_username"] == "Tester"


async def test_todo_item_can_only_be_answered_once(client, auth_headers):
    """Two staff hitting Dismiss together must not both win."""
    from app.services import todo

    raised = await todo.raise_item(
        GUILD,
        "rejoin",
        subject={"roblox_id": "99", "name": "Bob"},
        detail="Rejoined after a kick",
        actions=["dismiss", "ban"],
        dedupe="rejoin:99",
    )
    assert raised is not None

    with discord_stubs():
        first = await client.post(
            f"/{GUILD}/ResolveTodo/{raised['_id']}",
            headers=auth_headers,
            json={"action": "dismiss"},
        )
        second = await client.post(
            f"/{GUILD}/ResolveTodo/{raised['_id']}",
            headers=auth_headers,
            json={"action": "dismiss"},
        )

    assert first.status_code == 200
    assert second.status_code == 409

    with discord_stubs():
        feed = await client.get(f"/{GUILD}/GetTodo", headers=auth_headers)

    done = feed.json()["done"]
    assert [entry["id"] for entry in done] == [raised["_id"]]
    assert done[0]["resolution"]["by_username"] == "Tester"
    assert done[0]["status"] == "dismissed"


async def test_todo_raise_is_deduplicated_while_open(client, auth_headers):
    from app.services import todo

    first = await todo.raise_item(
        GUILD, "rejoin", subject={"roblox_id": "99", "name": "Bob"}, dedupe="rejoin:99"
    )
    second = await todo.raise_item(
        GUILD, "rejoin", subject={"roblox_id": "99", "name": "Bob"}, dedupe="rejoin:99"
    )

    assert first is not None
    assert second is None


async def test_expired_todo_runs_its_default_action_in_game(client, auth_headers):
    """Nobody clicked within the window, so the sweep bans on the panel's behalf."""
    from unittest.mock import AsyncMock, patch

    from app.core import db
    from app.services import scheduler, todo

    raised = await todo.raise_item(
        GUILD,
        "rejoin",
        subject={"roblox_id": "99", "name": "Bob"},
        actions=["dismiss", "ban"],
        dedupe="rejoin:99",
        deadline_seconds=120,
        default_action="ban",
    )
    assert raised is not None

    # Pull the deadline into the past rather than waiting two minutes.
    await db.todo_col().update_one({"_id": raised["_id"]}, {"$set": {"deadline_at": 1}})

    run = AsyncMock(return_value=(200, {}))
    with patch("app.services.prc.run_command", run):
        handled = await scheduler.sweep()

    assert handled == 1
    run.assert_awaited_once()
    assert run.await_args.args[1] == ":ban 99"

    document = await db.todo_col().find_one({"_id": raised["_id"]})
    assert document["status"] == "expired"
    assert document["resolution"]["by_username"] == "Auto"
    assert document["resolution"]["action"] == "ban"


async def test_failed_ban_hands_the_todo_item_back(client, auth_headers):
    """A rejected ER:LC command must not leave the item marked done."""
    from unittest.mock import AsyncMock, patch

    from app.services import todo

    raised = await todo.raise_item(
        GUILD,
        "rejoin",
        subject={"roblox_id": "99", "name": "Bob"},
        actions=["dismiss", "ban"],
        dedupe="rejoin:99",
    )

    with discord_stubs():
        with patch(
            "app.services.prc.run_command",
            AsyncMock(return_value=(422, {"message": "The private server is currently offline"})),
        ):
            response = await client.post(
                f"/{GUILD}/ResolveTodo/{raised['_id']}",
                headers=auth_headers,
                json={"action": "ban"},
            )

        assert response.status_code == 400
        feed = await client.get(f"/{GUILD}/GetTodo", headers=auth_headers)

    assert [entry["id"] for entry in feed.json()["open"]] == [raised["_id"]]


async def test_erlc_reads_cost_one_request(client, auth_headers):
    """Every log feed reads the shared snapshot instead of its own route."""
    from unittest.mock import AsyncMock, patch

    from app.core import db
    from app.services import prc

    await db.server_keys_col().insert_one({"_id": int(GUILD), "key": "server-key"})

    body = {
        "Name": "Test",
        "OwnerId": 1,
        "CoOwnerIds": [],
        "CurrentPlayers": 0,
        "MaxPlayers": 40,
        "JoinKey": "joinkey",
        "KillLogs": [{"Killer": "A:1", "Killed": "B:2", "Timestamp": 5}],
        "CommandLogs": [{"Player": "A:1", "Command": ":to B", "Timestamp": 6}],
        "JoinLogs": [],
        "ModCalls": [],
    }

    calls = {"n": 0}

    async def once(*args, **kwargs):
        calls["n"] += 1
        return 200, body

    prc.reset_state()
    with patch("app.services.prc.request", side_effect=once):
        with discord_stubs():
            await client.get(f"/{GUILD}/GetERLCKillLogs", headers=auth_headers)
            await client.get(f"/{GUILD}/GetERLCCommandLogs", headers=auth_headers)
            await client.get(f"/{GUILD}/GetERLCJoinLogs", headers=auth_headers)
            await client.get(f"/{GUILD}/GetERLCModLogs", headers=auth_headers)

    assert calls["n"] == 1


async def test_prc_holds_off_after_a_rate_limit(client, auth_headers):
    """A 429 parks the bucket so the next call never reaches ER:LC."""
    from unittest.mock import AsyncMock, patch

    import httpx

    from app.core import db
    from app.services import prc

    await db.server_keys_col().insert_one({"_id": int(GUILD), "key": "server-key"})
    prc.reset_state()

    limited = httpx.Response(
        429,
        headers={"Retry-After": "30", "content-type": "application/json"},
        json={"message": "slow down"},
    )

    sent = {"n": 0}

    async def send(*args, **kwargs):
        sent["n"] += 1
        return limited

    # `prc` imported `client` by name, so the patch has to land on `prc` itself.
    with patch("app.services.prc.client") as factory:
        factory.return_value = AsyncMock(request=AsyncMock(side_effect=send))
        first = await prc.request("GET", "/server", GUILD)
        second = await prc.request("GET", "/server", GUILD)

    assert first[0] == 429
    assert second[0] == 429
    # The second call was refused locally rather than sent.
    assert sent["n"] == 1
    assert prc.cooldown(f"server:{GUILD}") > 25


async def _arm_rejoin_watch(decision=120, window=1800, punishment="ban", panel_managed=True):
    """A guild whose kick timer is handed to the panel."""
    from app.core import db
    from app.services import settings as settings_service

    await db.settings_col().update_one(
        {"_id": int(GUILD)},
        {
            "$set": {
                "ERLC.kick_timer": {
                    "enabled": True,
                    "time": window,
                    "punishment": punishment,
                    "panel_managed": panel_managed,
                    "decision_seconds": decision,
                }
            }
        },
        upsert=True,
    )
    settings_service.forget(GUILD)


def _snapshot(commands=(), joins=()):
    return 200, {
        "Name": "Test",
        "OwnerId": 1,
        "CoOwnerIds": [],
        "CurrentPlayers": 1,
        "MaxPlayers": 40,
        "JoinKey": "joinkey",
        "CommandLogs": list(commands),
        "JoinLogs": list(joins),
        "Players": [],
        "Vehicles": [],
        "Queue": [],
    }


async def test_scanner_raises_a_rejoin_after_a_kick(client, session_token):
    import time
    from unittest.mock import AsyncMock, patch

    from app.core import db
    from app.services import scanner

    await _arm_rejoin_watch(decision=120)
    now = int(time.time())

    quiet = _snapshot(commands=[{"Player": "A:1", "Command": ":h hi", "Timestamp": now - 100}])
    kicked = _snapshot(
        commands=[
            {"Player": "A:1", "Command": ":h hi", "Timestamp": now - 100},
            {"Player": "Remote Server", "Command": ":kick Bob", "Timestamp": now - 20},
        ]
    )
    returned = _snapshot(
        commands=kicked[1]["CommandLogs"],
        joins=[{"Player": "Bob:99", "Join": True, "Timestamp": now}],
    )

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[quiet, kicked, returned])):
        await scanner.tick(GUILD)
        await scanner.tick(GUILD)
        await scanner.tick(GUILD)

    raised = await db.todo_col().find_one({"guild_id": GUILD, "kind": "rejoin"})

    assert raised is not None
    assert raised["subject"] == {"roblox_id": "99", "name": "Bob"}
    assert raised["default_action"] == "ban"
    assert raised["deadline_at"] == raised["created_at"] + 120
    assert raised["actions"] == ["dismiss", "ban"]


async def test_scanner_counts_panel_kicks_not_just_in_game_ones(client, session_token):
    """The bot skips "Remote Server" commands; kicking from the panel must count."""
    import time

    from app.services import scanner

    guild = scanner.GuildState()
    now = int(time.time())

    scanner.note_kicks(
        guild,
        [{"Player": "Remote Server", "Command": ":kick Bob", "Timestamp": now - 10}],
        1800,
    )

    assert "bob" in guild.kicked


async def test_scanner_reads_every_target_of_one_kick(client, session_token):
    import time

    from app.services import scanner

    guild = scanner.GuildState()
    now = int(time.time())

    scanner.note_kicks(
        guild,
        [{"Player": "Remote Server", "Command": ":kick Bob,Ann , Cal", "Timestamp": now - 5}],
        1800,
    )

    assert set(guild.kicked) == {"bob", "ann", "cal"}


async def test_scanner_ignores_a_rejoin_after_the_window(client, session_token):
    """A buffered join long after its kick is not a rejoin."""
    import time

    from app.core import db
    from app.services import scanner

    guild = scanner.GuildState()
    guild.primed = True
    now = int(time.time())

    scanner.note_kicks(
        guild, [{"Player": "Remote Server", "Command": ":kick Bob", "Timestamp": now - 30}], 1800
    )

    config = {"window": 60, "decision": 120, "punishment": "ban"}
    raised = await scanner.note_rejoins(
        GUILD,
        guild,
        # 400 seconds after the kick, far outside the 60 second window.
        [{"Player": "Bob:99", "Join": True, "Timestamp": now + 370}],
        config,
    )

    assert raised == 0
    assert await db.todo_col().find_one({"guild_id": GUILD}) is None


async def test_scanner_skips_guilds_that_did_not_hand_over(client, session_token):
    """With panel_managed off the bot still owns this, so we must not act."""
    from unittest.mock import AsyncMock, patch

    from app.services import scanner

    await _arm_rejoin_watch(panel_managed=False)

    call = AsyncMock(return_value=_snapshot())
    with patch("app.services.prc.snapshot", call):
        wait = await scanner.tick(GUILD)

    call.assert_not_awaited()
    assert wait == scanner.DISCOVERY_TICK
    assert GUILD not in await scanner.discover()


async def test_scanner_discovers_only_keyed_and_armed_guilds(client, session_token):
    from app.core import db
    from app.services import scanner

    await _arm_rejoin_watch()

    # Armed but with no server key, so there is nothing to poll.
    assert await scanner.discover() == set()

    await db.server_keys_col().insert_one({"_id": int(GUILD), "key": "server-key"})
    assert await scanner.discover() == {GUILD}


async def _arm_rdm(threshold=3, window=20, sniper_distance=250, sniper_repeats=2, calibration=False):
    from app.core import db
    from app.services import settings as settings_service

    await db.settings_col().update_one(
        {"_id": int(GUILD)},
        {
            "$set": {
                "ERLC.rdm_panel_managed": True,
                "ERLC.rdm_threshold": threshold,
                "ERLC.rdm_window": window,
                "ERLC.sniper_distance": sniper_distance,
                "ERLC.sniper_repeats": sniper_repeats,
                "ERLC.calibration": calibration,
            }
        },
        upsert=True,
    )
    settings_service.forget(GUILD)


def _kill(killer, killed, at):
    return {"Killer": killer, "Killed": killed, "Timestamp": at}


def _player(user_id, x, z, name="P"):
    return {
        "Player": f"{name}{user_id}:{user_id}",
        "Team": "Civilian",
        "Permission": "Normal",
        "Location": {"LocationX": x, "LocationZ": z, "PostalCode": "1", "StreetName": "S"},
    }


async def test_rdm_burst_raises_one_incident_with_its_victims(client, session_token):
    from unittest.mock import AsyncMock, patch

    from app.core import db
    from app.services import scanner

    await _arm_rdm(threshold=3, window=20)

    quiet = _snapshot()
    spree = _snapshot()
    spree[1]["KillLogs"] = [
        _kill("Bad:1", "Ann:2", 1000),
        _kill("Bad:1", "Cal:3", 1005),
        _kill("Bad:1", "Dee:4", 1012),
    ]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[quiet, spree])):
        await scanner.tick(GUILD)
        await scanner.tick(GUILD)

    raised = await db.todo_col().find({"guild_id": GUILD, "kind": "rdm"}).to_list(length=10)

    assert len(raised) == 1
    assert raised[0]["subject"]["name"] == "Bad"
    assert [victim["name"] for victim in raised[0]["payload"]["victims"]] == ["Ann", "Cal", "Dee"]
    assert raised[0]["actions"] == ["dismiss", "kick", "ban"]
    # No countdown: a human decides, nothing happens on its own.
    assert raised[0]["deadline_at"] == 0


async def test_kills_under_the_threshold_raise_nothing(client, session_token):
    from unittest.mock import AsyncMock, patch

    from app.core import db
    from app.services import scanner

    await _arm_rdm(threshold=4, window=20)

    quiet = _snapshot()
    spread = _snapshot()
    spread[1]["KillLogs"] = [_kill("Bad:1", "Ann:2", 1000), _kill("Bad:1", "Cal:3", 1005)]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[quiet, spread])):
        await scanner.tick(GUILD)
        await scanner.tick(GUILD)

    assert await db.todo_col().find_one({"guild_id": GUILD, "kind": "rdm"}) is None


async def test_self_kills_never_count_as_rdm(client, session_token):
    from app.services import scanner

    guild = scanner.GuildState()
    kills = scanner.fresh_kills(
        guild,
        [_kill("Bad:1", "Bad:1", 1000), _kill("Bad:1", "Bad:1", 1002)],
    )

    assert kills == []


async def test_sniper_needs_repeats_before_it_raises(client, session_token):
    """One long shot is not evidence; the second one is."""
    import time
    from unittest.mock import AsyncMock, patch

    from app.core import db
    from app.services import scanner

    await _arm_rdm(threshold=99, sniper_distance=250, sniper_repeats=2)
    now = int(time.time())

    # Killer and victim are 1000 map units apart, far past the threshold.
    players = [_player("1", 0.0, 0.0, "Bad"), _player("2", 1000.0, 0.0, "Ann")]

    first = _snapshot()
    first[1]["Players"] = players

    second = _snapshot()
    second[1]["Players"] = players
    second[1]["KillLogs"] = [_kill("Bad:1", "Ann:2", now)]

    third = _snapshot()
    third[1]["Players"] = players
    third[1]["KillLogs"] = [_kill("Bad:1", "Ann:2", now), _kill("Bad:1", "Ann:2", now + 1)]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[first, second, third])):
        await scanner.tick(GUILD)
        await scanner.tick(GUILD)
        after_one = await db.todo_col().find_one({"guild_id": GUILD, "kind": "sniper_rdm"})
        await scanner.tick(GUILD)

    assert after_one is None

    raised = await db.todo_col().find_one({"guild_id": GUILD, "kind": "sniper_rdm"})
    assert raised is not None
    assert raised["payload"]["distance"] == 1000


async def test_close_range_kills_are_not_snipes(client, session_token):
    import time
    from unittest.mock import AsyncMock, patch

    from app.core import db
    from app.services import scanner

    await _arm_rdm(threshold=99, sniper_distance=250, sniper_repeats=1)
    now = int(time.time())

    players = [_player("1", 0.0, 0.0, "Bad"), _player("2", 10.0, 10.0, "Ann")]

    first = _snapshot()
    first[1]["Players"] = players
    second = _snapshot()
    second[1]["Players"] = players
    second[1]["KillLogs"] = [_kill("Bad:1", "Ann:2", now)]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[first, second])):
        await scanner.tick(GUILD)
        await scanner.tick(GUILD)

    assert await db.todo_col().find_one({"guild_id": GUILD, "kind": "sniper_rdm"}) is None


async def test_a_kill_with_no_usable_position_is_skipped(client, session_token):
    """Stale samples say nothing about distance, so nothing is claimed."""
    from app.services import scanner

    guild = scanner.GuildState()
    guild.positions = [(1000, {"1": (0.0, 0.0), "2": (900.0, 0.0)})]

    # The kill is far outside the skew window from the only sample we hold.
    assert scanner.kill_distance(guild, "1", "2", 1000 + scanner.POSITION_SKEW + 5) is None
    # Inside it, the distance is usable.
    assert scanner.kill_distance(guild, "1", "2", 1005) == 900.0


async def test_calibration_records_movement_and_kill_distance(client, session_token):
    import time
    from unittest.mock import AsyncMock, patch

    from app.core import db
    from app.services import scanner

    await _arm_rdm(threshold=99, sniper_distance=0, calibration=True)
    now = int(time.time())

    first = _snapshot()
    first[1]["Players"] = [_player("1", 0.0, 0.0, "Bad"), _player("2", 300.0, 0.0, "Ann")]

    # Bad moved 50 units between ticks.
    second = _snapshot()
    second[1]["Players"] = [_player("1", 50.0, 0.0, "Bad"), _player("2", 300.0, 0.0, "Ann")]
    second[1]["KillLogs"] = [_kill("Bad:1", "Ann:2", now)]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[first, second])):
        await scanner.tick(GUILD)
        _rewind(GUILD)
        await scanner.tick(GUILD)

    movement = await db.calibration_col().find({"kind": "movement"}).to_list(length=20)
    kills = await db.calibration_col().find({"kind": "kill_distance"}).to_list(length=20)

    assert 50.0 in [row["value"] for row in movement]
    assert [row["value"] for row in kills] == [250.0]


async def test_calibration_summary_reports_percentiles(client, auth_headers):
    from app.core import db

    await db.calibration_col().insert_many(
        [
            {"guild_id": GUILD, "kind": "movement", "value": float(value), "at": 1}
            for value in range(1, 101)
        ]
    )

    with discord_stubs():
        response = await client.get(f"/{GUILD}/GetCalibration", headers=auth_headers)

    body = response.json()
    assert body["movement"]["samples"] == 100
    assert body["movement"]["p50"] == 51.0
    assert body["movement"]["max"] == 100.0
    assert body["kill_distance"]["samples"] == 0


async def test_position_sample_exactly_at_the_skew_limit_still_counts(client, session_token):
    from app.services import scanner

    guild = scanner.GuildState()
    guild.positions = [(1000, {"1": (0.0, 0.0), "2": (900.0, 0.0)})]

    assert scanner.kill_distance(guild, "1", "2", 1000 + scanner.POSITION_SKEW) == 900.0
    assert scanner.kill_distance(guild, "1", "2", 1000 + scanner.POSITION_SKEW + 1) is None


async def _arm_map(teleport_distance=400):
    from app.core import db
    from app.services import settings as settings_service

    await db.settings_col().update_one(
        {"_id": int(GUILD)},
        {
            "$set": {
                "ERLC.rdm_panel_managed": True,
                "ERLC.rdm_threshold": 99,
                "ERLC.sniper_distance": 0,
                "ERLC.teleport_distance": teleport_distance,
            }
        },
        upsert=True,
    )
    settings_service.forget(GUILD)


def _rewind(guild_id, seconds=15):
    """Pretend the previous position sample was a normal tick ago.

    Tests run their ticks inside the same second, and movement is scaled by the
    real gap between samples, so without this every test would measure nothing.
    """
    from app.services import scanner

    scanner.state(guild_id).last_sample -= seconds


async def test_an_unexplained_jump_flags_the_player(client, session_token):
    from unittest.mock import AsyncMock, patch

    from app.services import scanner

    await _arm_map(teleport_distance=400)

    here = _snapshot()
    here[1]["Players"] = [_player("1", 0.0, 0.0, "Bad")]

    # 1000 map units in one tick, with nothing in the command log to explain it.
    there = _snapshot()
    there[1]["Players"] = [_player("1", 1000.0, 0.0, "Bad")]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[here, there])):
        await scanner.tick(GUILD)
        _rewind(GUILD)
        await scanner.tick(GUILD)

    flags = scanner.flags_for(GUILD)
    assert "1" in flags
    assert flags["1"]["moved"] == 1000


async def test_a_jump_explained_by_a_teleport_is_not_flagged(client, session_token):
    """`:to` on that player is exactly what a legitimate jump looks like."""
    import time
    from unittest.mock import AsyncMock, patch

    from app.services import scanner

    await _arm_map(teleport_distance=400)
    now = int(time.time())

    here = _snapshot()
    here[1]["Players"] = [_player("1", 0.0, 0.0, "Bad")]

    there = _snapshot()
    there[1]["Players"] = [_player("1", 1000.0, 0.0, "Bad")]
    there[1]["CommandLogs"] = [
        {"Player": "Mod:7", "Command": ":to Bad1", "Timestamp": now}
    ]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[here, there])):
        await scanner.tick(GUILD)
        _rewind(GUILD)
        await scanner.tick(GUILD)

    assert scanner.flags_for(GUILD) == {}


async def test_a_player_who_just_joined_is_not_flagged(client, session_token):
    import time
    from unittest.mock import AsyncMock, patch

    from app.services import scanner

    await _arm_map(teleport_distance=400)
    now = int(time.time())

    here = _snapshot()
    here[1]["Players"] = [_player("1", 0.0, 0.0, "Bad")]

    there = _snapshot()
    there[1]["Players"] = [_player("1", 1000.0, 0.0, "Bad")]
    there[1]["JoinLogs"] = [{"Player": "Bad1:1", "Join": True, "Timestamp": now}]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[here, there])):
        await scanner.tick(GUILD)
        _rewind(GUILD)
        await scanner.tick(GUILD)

    assert scanner.flags_for(GUILD) == {}


async def test_ordinary_driving_is_not_flagged(client, session_token):
    from unittest.mock import AsyncMock, patch

    from app.services import scanner

    await _arm_map(teleport_distance=400)

    here = _snapshot()
    here[1]["Players"] = [_player("1", 0.0, 0.0, "Bad")]
    there = _snapshot()
    there[1]["Players"] = [_player("1", 120.0, 60.0, "Bad")]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[here, there])):
        await scanner.tick(GUILD)
        _rewind(GUILD)
        await scanner.tick(GUILD)

    assert scanner.flags_for(GUILD) == {}


async def test_a_flag_expires(client, session_token):
    import time

    from app.services import scanner

    guild = scanner.state(GUILD)
    guild.flags["1"] = {"until": int(time.time()) - 1, "moved": 900, "reason": "old"}

    assert scanner.flags_for(GUILD) == {}


async def test_positions_endpoint_drops_players_with_no_location(client, auth_headers):
    from unittest.mock import AsyncMock, patch

    from app.core import db

    await db.server_keys_col().insert_one({"_id": int(GUILD), "key": "server-key"})

    body = _snapshot()[1]
    body["Players"] = [
        _player("1", -120.5, 40.25, "Bad"),
        {"Player": "Ghost:2", "Team": "Civilian", "Permission": "Normal"},
    ]

    with discord_stubs():
        with patch("app.services.prc.snapshot", AsyncMock(return_value=(200, body))):
            response = await client.get(f"/{GUILD}/GetERLCPositions", headers=auth_headers)

    players = response.json()["Players"]

    assert [entry["ID"] for entry in players] == ["1"]
    assert players[0]["X"] == -120.5
    assert players[0]["Z"] == 40.25
    assert players[0]["Flagged"] is False
    # Both counts, so the map can say why it looks empty.
    assert response.json()["Total"] == 2


async def test_a_long_gap_between_samples_is_not_a_teleport(client, session_token):
    """Ticks are not evenly spaced, and a slow one must not look like a jump."""
    from unittest.mock import AsyncMock, patch

    from app.services import scanner

    await _arm_map(teleport_distance=1500)

    here = _snapshot()
    here[1]["Players"] = [_player("1", 0.0, 0.0, "Bad")]
    there = _snapshot()
    there[1]["Players"] = [_player("1", 1400.0, 0.0, "Bad")]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[here, there])):
        await scanner.tick(GUILD)
        # Four ticks worth of driving, arriving in one sample.
        _rewind(GUILD, 60)
        await scanner.tick(GUILD)

    # 1400 units over 60s is 350 per tick, nowhere near the threshold.
    assert scanner.flags_for(GUILD) == {}


async def test_a_gap_beyond_the_limit_measures_nothing(client, session_token):
    from unittest.mock import AsyncMock, patch

    from app.services import scanner

    await _arm_map(teleport_distance=100)

    here = _snapshot()
    here[1]["Players"] = [_player("1", 0.0, 0.0, "Bad")]
    there = _snapshot()
    there[1]["Players"] = [_player("1", 3000.0, 0.0, "Bad")]

    with patch("app.services.prc.snapshot", AsyncMock(side_effect=[here, there])):
        await scanner.tick(GUILD)
        _rewind(GUILD, scanner.MAX_SAMPLE_GAP + 10)
        await scanner.tick(GUILD)

    assert scanner.flags_for(GUILD) == {}


async def test_decisions_reach_the_bot_in_its_shape(client, auth_headers):
    with discord_stubs():
        created = await client.post(f"/{GUILD}/CreateApplication", headers=auth_headers, json={"title": "Staff"})
        application_id = created.json()["id"]
        await client.patch(
            f"/{GUILD}/{application_id}/SaveApplication",
            headers=auth_headers,
            json={
                "acceptingResponses": True,
                "alertChannel": "777",
                "alertRoles": ["888"],
                "rolesAddedOnApproval": ["111"],
                "rolesRemovedOnDenial": ["222"],
                "decisionEmbeds": {"denyDM": {"content": "Sorry {user}"}},
            },
        )

        with patch("app.services.botipc.notify", AsyncMock(return_value=True)) as notified:
            submitted = await client.post(
                f"/{GUILD}/{application_id}/SubmitResponse", headers=auth_headers, json={"answers": {}}
            )
            path, alert = notified.await_args.args
            assert path == "/notify_new_application"
            assert alert["channel_id"] == 777 and alert["application_name"] == "Staff"
            assert alert["ping_roles"] == ["888"]

            response_id = submitted.json()["responseID"]
            await client.post(
                f"/{GUILD}/{response_id}/DenyApplication", headers=auth_headers, json={"reason": "Not yet"}
            )
            path, decision = notified.await_args.args

        assert path == "/deny_application"
        assert decision["user"] == int(USER) and decision["guild"] == int(GUILD)
        assert decision["roles"] == [] and decision["remove_roles"] == ["222"]
        assert decision["note"] == "Not yet" and decision["application_name"] == "Staff"
        assert decision["message"] == {"content": "Sorry {user}"} and decision["submitted"] > 0

        deleted = await client.delete(f"/{GUILD}/{response_id}/DeleteResponse", headers=auth_headers)
        assert deleted.status_code == 200
