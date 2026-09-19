"""Store Discord ids as integers, whatever shape they arrive in.

The dashboard works in strings, because that is what Discord's API returns and
what the browser's pickers compare. The bot works in integers, because that is
what `discord.py` gives for `member.roles` and what `guild.get_role` keys on.
Whichever wrote a setting last decided its type, so a single list could hold
both and a comparison against it would match only half the entries.

Normalising on the way in ends that: settings hold integers, and the dashboard
stringifies them again when it reads. Two rules keep it safe:

* only keys that name a role or a channel are considered, so a prefix or a
  message body is never touched, and
* only values that already look like a snowflake are converted, so a key
  holding a name rather than an id is left alone.

`_id` is deliberately not matched. It is the guild id and the document key.
"""

import re
from typing import Any

SNOWFLAKE = re.compile(r"^\d{17,20}$")

# Keys whose names do not say "role" or "channel" but which hold ids anyway.
EXTRA_KEYS = {"kill_logs", "player_logs", "rdm_mentionables"}


def holds_ids(key: str) -> bool:
    """Whether a settings key is one that stores role or channel ids."""
    name = str(key).lower()
    if name in EXTRA_KEYS:
        return True
    if name in {"role", "roles", "channel", "channels", "channel_id"}:
        return True
    return name.endswith(("_role", "_roles", "_channel", "_channels", "_channel_id"))


def _one(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str) and SNOWFLAKE.match(value):
        return int(value)
    return value


def normalise(value: Any, key: str = "") -> Any:
    """A copy of `value` with every role and channel id stored as an integer."""
    if isinstance(value, dict):
        return {name: normalise(entry, name) for name, entry in value.items()}

    if isinstance(value, list):
        # A list inherits the key it hangs off, so `role: [...]` converts.
        return [normalise(entry, key) for entry in value]

    return _one(value) if holds_ids(key) else value
