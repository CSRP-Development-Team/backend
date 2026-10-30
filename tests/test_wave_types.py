from unittest.mock import AsyncMock, patch

from tests.conftest import GUILD, OTHER, USER


def _shift(user: str, kind: str | None, hours: int) -> dict:
    shift = {"UserID": user, "StartEpoch": 1_000, "EndEpoch": 1_000 + hours * 3600, "Breaks": []}
    if kind is not None:
        shift["Type"] = kind
    return shift


async def test_rankings_split_by_shift_type(client):
    from app.services import settings as settings_service, waves

    shifts = [_shift(USER, "Patrol", 3), _shift(OTHER, "Patrol", 1), _shift(OTHER, None, 5)]
    with patch.object(settings_service, "load", AsyncMock(return_value={})), patch(
        "app.services.botipc.member_profiles", AsyncMock(return_value={})
    ):
        split = await waves.rank_by_type(GUILD, shifts)
        assert list(split) == ["Default", "Patrol"]
        assert [entry["user_id"] for entry in split["Patrol"]] == [USER, OTHER]
        assert split["Patrol"][0]["seconds"] == 3 * 3600
        assert [entry["user_id"] for entry in split["Default"]] == [OTHER]

        assert await waves.rank_by_type(GUILD, shifts[:2]) == {}
