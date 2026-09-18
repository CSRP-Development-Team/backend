"""Background work the panel needs running whether or not anyone is watching.

Right now that is one job: answering To Do items whose countdown ran out. A
kicked player rejoining has to be dealt with even when every staff member has
the panel closed, so the decision cannot live in a browser.

Polling the live server is `services/scanner.py`, which is a separate loop with
its own cadence. This one only touches Mongo.
"""

import asyncio
import logging

from app.core.util import text
from app.services import todo

logger = logging.getLogger(__name__)

TICK_SECONDS = 5.0

_task: asyncio.Task | None = None


async def sweep() -> int:
    """Answer every item past its deadline. Returns how many were handled."""
    claimed = await todo.claim_due()

    for document in claimed:
        action = text(document.get("default_action"), "dismiss")
        outcome = await todo.execute(document, action)
        await todo.announce(document)

        if not outcome.ok:
            logger.warning(
                "to do %s expired but its %s action failed: %s",
                document.get("_id"),
                action,
                outcome.message,
            )

    return len(claimed)


async def _loop() -> None:
    while True:
        try:
            await sweep()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("to do sweep failed")

        await asyncio.sleep(TICK_SECONDS)


def start() -> None:
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.ensure_future(_loop())


async def stop() -> None:
    global _task
    if _task is None:
        return

    _task.cancel()
    try:
        await _task
    except (asyncio.CancelledError, Exception):
        pass
    _task = None
