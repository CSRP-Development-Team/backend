"""One place that decides how much time a member owes.

Three things feed into it:

* the server wide quota,
* per role quotas, which raise or exempt: a role set to 0 is an exemption,
* reduced quota roles, which lower an existing quota without creating one.

The last is the subtle one. A timezone role that halves quota should halve it
for the people who have a quota, and leave alone anyone whose role already
exempts them. So a reduction is only ever applied to a non zero quota, and only
ever downwards: it can never hand somebody a quota they did not already owe, and
can never raise one.
"""

from typing import Any, Iterable

from app.core.util import integer


def _pairs(entries: Any) -> dict[str, int]:
    return {
        str(entry.get("role")): integer(entry.get("quota"))
        for entry in entries or []
        if isinstance(entry, dict) and entry.get("role") is not None
    }


def resolve(shift_settings: dict, member_role_ids: Iterable[Any]) -> int:
    """Seconds this member owes, given the roles they hold."""
    held = {str(entry) for entry in member_role_ids}

    quota = integer(shift_settings.get("quota"))
    for role_id, role_quota in _pairs(shift_settings.get("role_quotas")).items():
        if role_id in held:
            quota = max(quota, role_quota)

    # A role that exempts somebody stays an exemption, whatever else they hold.
    if quota <= 0:
        return 0

    reductions = [
        role_quota
        for role_id, role_quota in _pairs(shift_settings.get("reduced_quotas")).items()
        if role_id in held and role_quota > 0
    ]
    if reductions:
        quota = min(quota, min(reductions))

    return max(0, quota)
