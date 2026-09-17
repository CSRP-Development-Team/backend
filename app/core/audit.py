import logging

from app.core import db
from app.core.util import new_id, now

logger = logging.getLogger(__name__)

LEVEL_NAMES = {0: "Member", 1: "Moderator", 2: "Administrator", 3: "Management"}


async def record(
    guild_id: str,
    user_id: str,
    username: str,
    level: int,
    action: str,
    path: str,
    details: object = None,
) -> None:
    """Append one entry to the guild audit log read by /GetGuildAuditLogs."""
    if not db.available():
        return

    try:
        await db.audit_col().insert_one(
            {
                "_id": new_id(),
                "id": new_id(),
                "guild_id": str(guild_id),
                "timestamp": now(),
                "user_id": str(user_id),
                "username": username,
                "access_level": LEVEL_NAMES.get(level, "Member"),
                "action": action,
                "path": path,
                "details": details,
            }
        )
    except Exception as exc:  # pragma: no cover - auditing must never break a request
        logger.warning("Could not write audit entry for guild %s: %s", guild_id, exc)
