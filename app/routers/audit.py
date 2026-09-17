from fastapi import APIRouter, Query

from app.core import db, permissions
from app.core.auth import Guild
from app.core.util import integer, jsonable, text

router = APIRouter(tags=["audit"])


@router.get("/{guild_id}/GetGuildAuditLogs")
async def guild_audit_logs(
    context: Guild, limit: int = Query(default=25), offset: int = Query(default=0)
) -> dict:
    context.require(permissions.MANAGEMENT, permissions.view_key("audit-log"))

    if not db.available():
        return {"logs": [], "total": 0}

    query = {"guild_id": context.guild_id}
    size = max(1, min(100, limit))

    cursor = (
        db.audit_col().find(query).sort("timestamp", -1).skip(max(0, offset)).limit(size)
    )
    documents = await cursor.to_list(length=size)

    return {
        "logs": [
            {
                "id": str(entry.get("id") or entry.get("_id", "")),
                "timestamp": integer(entry.get("timestamp")),
                "user_id": str(entry.get("user_id", "")),
                "username": text(entry.get("username")),
                "access_level": text(entry.get("access_level")),
                "action": text(entry.get("action")),
                "path": text(entry.get("path")),
                "details": jsonable(entry.get("details")),
            }
            for entry in documents
        ],
        "total": await db.audit_col().count_documents(query),
    }
