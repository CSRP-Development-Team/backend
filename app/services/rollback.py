"""Background execution of an ER:LC command rollback.

The dashboard polls `/GetRollbackProgress`, so the work runs detached and only
writes progress back to Mongo.
"""

import asyncio
import logging

from app.core import db
from app.services import prc

logger = logging.getLogger(__name__)

GAP_SECONDS = 1.5

_running: dict[str, asyncio.Task] = {}


async def _execute(guild_id: str, actions: list[dict]) -> None:
    completed = 0
    succeeded = 0
    failed = 0
    commands = [
        {"command": action["reverse_command"], "completed": False, "success": False, "error": ""}
        for action in actions
    ]

    async def write(current: str, in_progress: bool) -> None:
        await db.rollbacks_col().update_one(
            {"_id": guild_id},
            {
                "$set": {
                    "progress": {
                        "in_progress": in_progress,
                        "total_commands": len(actions),
                        "completed_count": completed,
                        "failure_count": failed,
                        "success_count": succeeded,
                        "percent_done": int(completed / len(actions) * 100) if actions else 100,
                        "current_command": current,
                        "has_failed": failed > 0,
                        "error": "",
                        "commands": commands,
                    }
                }
            },
            upsert=True,
        )

    for index, action in enumerate(actions):
        command = action["reverse_command"]
        await write(command, True)

        status, body = await prc.run_command(guild_id, command)
        commands[index]["completed"] = True

        if status == 200:
            commands[index]["success"] = True
            succeeded += 1
        else:
            commands[index]["error"] = str(body.get("message") or f"PRC responded {status}")
            failed += 1

        completed += 1
        if index + 1 < len(actions):
            await asyncio.sleep(GAP_SECONDS)

    await write("", False)
    _running.pop(guild_id, None)


def run_rollback(guild_id: str, actions: list[dict]) -> None:
    if not actions or guild_id in _running:
        return

    task = asyncio.ensure_future(_execute(guild_id, actions))
    task.add_done_callback(lambda done: _running.pop(guild_id, None))
    _running[guild_id] = task
