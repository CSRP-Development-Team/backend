"""One off: store every role and channel id in `settings` as an integer.

The dashboard used to write ids as strings while the bot wrote them as
integers, so a single list could hold both and comparisons against it matched
only half the entries. `app.services.settings.save` now normalises on the way
in; this brings what is already stored into line.

Safe to run more than once: it rewrites only the documents that would actually
change, and it never touches `_id`.

    python3 scripts/normalise_setting_ids.py           # report, change nothing
    python3 scripts/normalise_setting_ids.py --apply   # write the changes
"""

import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import db  # noqa: E402
from app.core.snowflakes import SNOWFLAKE, holds_ids, normalise  # noqa: E402


def differences(before, after, path=""):
    """Every leaf that normalising would change, as (path, old, new)."""
    if isinstance(before, dict):
        for key in before:
            yield from differences(before[key], after.get(key), f"{path}.{key}" if path else key)
    elif isinstance(before, list):
        for index, entry in enumerate(before):
            if index < len(after):
                yield from differences(entry, after[index], f"{path}[{index}]")
    elif before != after or type(before) is not type(after):
        yield path, before, after


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write the changes")
    args = parser.parse_args()

    db.connect()
    if not db.available():
        print("MongoDB is not configured; set MONGO_URL.")
        return 1

    scanned = 0
    stale = 0
    converted = 0

    cursor = db.settings_col().find({})
    async for document in cursor:
        scanned += 1
        guild_id = document.get("_id")

        body = {key: value for key, value in document.items() if key != "_id"}
        fixed = normalise(body)
        if fixed == body:
            continue

        changes = list(differences(body, fixed))
        if not changes:
            continue

        stale += 1
        converted += len(changes)
        print(f"\nguild {guild_id}: {len(changes)} id(s)")
        for where, old, new in changes[:12]:
            print(f"   {where}: {old!r} -> {new!r}")
        if len(changes) > 12:
            print(f"   ... and {len(changes) - 12} more")

        if args.apply:
            await db.settings_col().update_one({"_id": guild_id}, {"$set": fixed})

    print(
        f"\n{scanned} document(s) scanned, {stale} needing changes, {converted} id(s) "
        + ("converted." if args.apply else "would be converted. Re-run with --apply to write.")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
