"""Mark outstanding BOLOs as complete in bulk.

Written for a migration from another bot, which arrives with every BOLO still
open. Completing them one at a time through the panel is not practical at that
volume, and the panel's own auto-complete bans each player in game first, which
is not wanted here.

Completion is recorded the way the panel records it, by rewriting the reason,
so the same phrase that hides a BOLO from the panel hides these. The `Type` is
deliberately left as BOLO: the panel flips it to Ban when completing one by
hand, which would falsely record a ban against every player in the import.

    python3 scripts/complete_bolos.py <guild_id>            # report, change nothing
    python3 scripts/complete_bolos.py <guild_id> --apply    # write the changes
    python3 scripts/complete_bolos.py <guild_id> --apply --by "Noah"
"""

import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import db  # noqa: E402
from app.core.util import text  # noqa: E402

MARKER = "marked as complete"


def note(reason: str, moderator: str, by: str) -> str:
    """The same sentence the panel writes when a BOLO is completed."""
    original = reason or "not recorded"
    return (
        f"BOLO {MARKER} by {by}. "
        f"Original BOLO Reason was {original} made by {moderator or 'an unknown moderator'}."
    )


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("guild_id", help="the guild whose BOLOs to complete")
    parser.add_argument("--apply", action="store_true", help="write the changes")
    parser.add_argument(
        "--by", default="a bulk cleanup", help="who the completion is recorded against"
    )
    args = parser.parse_args()

    db.connect()
    if not db.available():
        print("MongoDB is not configured; set MONGO_URL.")
        return 1

    query = {
        "Guild": int(args.guild_id),
        "Type": "BOLO",
        "Reason": {"$not": {"$regex": MARKER, "$options": "i"}},
    }

    total = await db.punishments_col().count_documents(query)
    if not total:
        print("No outstanding BOLOs in that guild.")
        return 0

    print(f"{total} outstanding BOLO(s) in guild {args.guild_id}.\n")

    shown = 0
    done = 0
    cursor = db.punishments_col().find(query)

    async for document in cursor:
        rewritten = note(
            text(document.get("Reason")),
            text(document.get("Moderator")),
            args.by,
        )

        if shown < 3:
            print(f"  {text(document.get('Username')) or 'unknown'}")
            print(f"    before: {text(document.get('Reason'))[:90]}")
            print(f"    after:  {rewritten[:90]}")
            shown += 1

        if args.apply:
            await db.punishments_col().update_one(
                {"_id": document["_id"]}, {"$set": {"Reason": rewritten}}
            )
            done += 1

    if args.apply:
        print(f"\n{done} BOLO(s) marked complete.")
    else:
        print(f"\n{total} BOLO(s) would be marked complete. Re-run with --apply to write.")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
