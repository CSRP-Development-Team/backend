"""Bring inactivity points across from a previous bot.

Takes a JSON file of already resolved members, each with a Discord id and a
number of points, and writes one point document per point so the new ledger
adds up to the same totals.

Imported points are backdated past the award cooldown on purpose. Dated now,
they would count as recent and stop the next wave from awarding a point that
was genuinely earned; the ledger only sums unvoided points, so the total is
the same either way.

    python3 scripts/import_activity_points.py <guild_id> <file.json>
    python3 scripts/import_activity_points.py <guild_id> <file.json> --apply

The file is a list of {"user_id", "points"}, optionally with "display" and
"matched_as" for the report.
"""

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import db  # noqa: E402
from app.core.util import new_id, now  # noqa: E402
from app.services import inactivity  # noqa: E402

REASON = "Imported from the previous bot"
BACKDATE = 8 * 86_400


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("guild_id")
    parser.add_argument("file", help="JSON list of {user_id, points}")
    parser.add_argument("--apply", action="store_true", help="write the points")
    args = parser.parse_args()

    db.connect()
    if not db.available():
        print("MongoDB is not configured; set MONGO_URL.")
        return 1

    rows = json.load(open(args.file))
    stamp = now() - BACKDATE

    stored = await inactivity.ledger(args.guild_id)
    already = {entry["user_id"]: entry["points"] for entry in stored}

    written = 0
    skipped = 0

    print(f"{'member':24} {'discord id':20} {'have':>5} {'add':>4}  result")
    for row in rows:
        user_id = str(row["user_id"])
        points = int(row["points"])
        label = row.get("matched_as") or row.get("display") or user_id

        # Re-running must not double up, so anyone already holding points is
        # left alone rather than topped up.
        if already.get(user_id):
            print(f"  {label:22} {user_id:20} {already[user_id]:>5} {points:>4}  skipped, already has points")
            skipped += 1
            continue

        print(f"  {label:22} {user_id:20} {already.get(user_id, 0):>5} {points:>4}  {'written' if args.apply else 'would write'}")

        if not args.apply:
            continue

        for _ in range(points):
            await db.activity_points_col().insert_one(
                {
                    "_id": new_id(),
                    "guild_id": str(args.guild_id),
                    "user_id": user_id,
                    "username": label,
                    "wave_id": "",
                    "wave_number": 0,
                    "awarded_at": stamp,
                    "seconds": 0,
                    "quota": 0,
                    "reason": REASON,
                    "imported": True,
                    "voided": False,
                }
            )
            written += 1

    total = sum(int(r["points"]) for r in rows)
    if args.apply:
        print(f"\n{written} point(s) written across {len(rows) - skipped} member(s). {skipped} skipped.")
    else:
        print(f"\n{total} point(s) across {len(rows)} member(s) would be written. Re-run with --apply.")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
