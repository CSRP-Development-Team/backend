import logging
from typing import Any

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorCollection, AsyncIOMotorDatabase

from app import config

logger = logging.getLogger(__name__)

_client: AsyncIOMotorClient | None = None


def connect() -> None:
    global _client
    if _client is not None or not config.MONGO_URL:
        if not config.MONGO_URL:
            logger.warning("MONGO_URL is not set, database backed routes will return empty data")
        return

    _client = AsyncIOMotorClient(
        config.MONGO_URL,
        tz_aware=False,
        serverSelectionTimeoutMS=5000,
        connectTimeoutMS=5000,
    )


def close() -> None:
    global _client
    if _client is not None:
        _client.close()
        _client = None


def available() -> bool:
    return _client is not None


def database(name: str) -> AsyncIOMotorDatabase:
    if _client is None:
        raise RuntimeError("MongoDB is not configured")
    return _client[name]


def collection(name: str, db: str | None = None) -> AsyncIOMotorCollection:
    return database(db or config.DB_NAME)[name]


# --- bot owned collections (database `erm`) ---------------------------------


def settings_col() -> AsyncIOMotorCollection:
    return collection("settings")


def shifts_col() -> AsyncIOMotorCollection:
    return collection("shift_management")


def punishments_col() -> AsyncIOMotorCollection:
    return collection("punishments")


def infractions_col() -> AsyncIOMotorCollection:
    return collection("infractions")


def loas_col() -> AsyncIOMotorCollection:
    return collection("leave_of_absences")


def server_keys_col() -> AsyncIOMotorCollection:
    return collection("server_keys")


def oauth2_col() -> AsyncIOMotorCollection:
    return collection("oauth2")


def sessions_col() -> AsyncIOMotorCollection:
    return collection("sessions")


def analytics_col() -> AsyncIOMotorCollection:
    return collection("analytics")


def punishment_types_col() -> AsyncIOMotorCollection:
    return collection("punishment_types")


def saved_logs_col() -> AsyncIOMotorCollection:
    return collection("saved_logs")


def logged_commands_col() -> AsyncIOMotorCollection:
    return collection("logged_command_data")


def recovery_col() -> AsyncIOMotorCollection:
    return collection("recovery")


def reminders_col() -> AsyncIOMotorCollection:
    return collection("reminders")


# --- whitelabel (database `ERMProcessing`) ----------------------------------


def whitelabel_col() -> AsyncIOMotorCollection:
    return collection("Instances", config.WHITELABEL_DB_NAME)


# --- panel owned collections (database `UserIdentity`) ----------------------


def panel(name: str) -> AsyncIOMotorCollection:
    return collection(name, config.PANEL_DB_NAME)


def panel_sessions_col() -> AsyncIOMotorCollection:
    return panel("panel_sessions")


def oauth_states_col() -> AsyncIOMotorCollection:
    return panel("panel_oauth_states")


def preferences_col() -> AsyncIOMotorCollection:
    return panel("panel_preferences")


def notifications_col() -> AsyncIOMotorCollection:
    return panel("panel_notifications")


def pinned_col() -> AsyncIOMotorCollection:
    return panel("panel_pinned_guilds")


def audit_col() -> AsyncIOMotorCollection:
    return panel("panel_audit_logs")


def permissions_col() -> AsyncIOMotorCollection:
    return panel("panel_permissions")


def documentation_col() -> AsyncIOMotorCollection:
    return panel("panel_documentation")


def priorities_col() -> AsyncIOMotorCollection:
    return panel("panel_priorities")


def staff_requests_col() -> AsyncIOMotorCollection:
    return panel("panel_staff_requests")


def panel_commands_col() -> AsyncIOMotorCollection:
    return panel("panel_commands")


def applications_col() -> AsyncIOMotorCollection:
    return panel("panel_applications")


def responses_col() -> AsyncIOMotorCollection:
    return panel("panel_application_responses")


def overview_col() -> AsyncIOMotorCollection:
    return panel("panel_overview")


def affiliates_col() -> AsyncIOMotorCollection:
    return panel("panel_affiliates")


def presets_col() -> AsyncIOMotorCollection:
    return panel("panel_punishment_presets")


def snapshots_col() -> AsyncIOMotorCollection:
    return panel("panel_shift_snapshots")


def session_history_col() -> AsyncIOMotorCollection:
    return panel("panel_session_history")


def webhook_tokens_col() -> AsyncIOMotorCollection:
    return panel("panel_webhook_tokens")


def rollbacks_col() -> AsyncIOMotorCollection:
    return panel("panel_rollbacks")


def uploads_col() -> AsyncIOMotorCollection:
    return panel("panel_uploads")


def todo_col() -> AsyncIOMotorCollection:
    return panel("panel_todo")


def calibration_col() -> AsyncIOMotorCollection:
    return panel("panel_calibration")


def shift_waves_col() -> AsyncIOMotorCollection:
    return panel("panel_shift_waves")


def activity_points_col() -> AsyncIOMotorCollection:
    return panel("panel_activity_points")


def inactivity_terminations_col() -> AsyncIOMotorCollection:
    return panel("panel_inactivity_terminations")


def departments_col() -> AsyncIOMotorCollection:
    return panel("panel_departments")


def department_shifts_col() -> AsyncIOMotorCollection:
    return panel("panel_department_shifts")


def department_members_col() -> AsyncIOMotorCollection:
    return panel("panel_department_members")


def department_records_col() -> AsyncIOMotorCollection:
    return panel("panel_department_records")


def department_deployments_col() -> AsyncIOMotorCollection:
    return panel("panel_department_deployments")


def department_loas_col() -> AsyncIOMotorCollection:
    return panel("panel_department_loas")


INDEXES: list[tuple[str, str, list[tuple[str, Any]], dict[str, Any]]] = [
    (config.PANEL_DB_NAME, "panel_sessions", [("token", 1)], {"unique": True}),
    (config.PANEL_DB_NAME, "panel_sessions", [("expires_at", 1)], {"expireAfterSeconds": 0}),
    (config.PANEL_DB_NAME, "panel_oauth_states", [("created_at", 1)], {"expireAfterSeconds": 900}),
    (config.PANEL_DB_NAME, "panel_notifications", [("discordId", 1), ("time", -1)], {}),
    (config.PANEL_DB_NAME, "panel_audit_logs", [("guild_id", 1), ("timestamp", -1)], {}),
    (config.PANEL_DB_NAME, "panel_commands", [("guild_id", 1), ("epoch", -1)], {}),
    (config.PANEL_DB_NAME, "panel_priorities", [("guild_id", 1), ("status", 1)], {}),
    (config.PANEL_DB_NAME, "panel_staff_requests", [("guild_id", 1), ("created_at", -1)], {}),
    (config.PANEL_DB_NAME, "panel_applications", [("guildID", 1)], {}),
    (config.PANEL_DB_NAME, "panel_application_responses", [("applicationID", 1)], {}),
    (config.PANEL_DB_NAME, "panel_session_history", [("guild_id", 1), ("started_at", -1)], {}),
    (config.PANEL_DB_NAME, "panel_webhook_tokens", [("token", 1)], {"unique": True}),
    (config.PANEL_DB_NAME, "panel_todo", [("guild_id", 1), ("status", 1), ("created_at", -1)], {}),
    (config.PANEL_DB_NAME, "panel_todo", [("status", 1), ("deadline_at", 1)], {}),
    (config.PANEL_DB_NAME, "panel_todo", [("guild_id", 1), ("kind", 1), ("dedupe", 1)], {}),
    (config.PANEL_DB_NAME, "panel_todo", [("expires_at", 1)], {"expireAfterSeconds": 0}),
    (config.PANEL_DB_NAME, "panel_calibration", [("guild_id", 1), ("kind", 1)], {}),
    (config.PANEL_DB_NAME, "panel_calibration", [("expires_at", 1)], {"expireAfterSeconds": 0}),
    (config.PANEL_DB_NAME, "panel_shift_waves", [("guild_id", 1), ("start_at", -1)], {}),
    (config.PANEL_DB_NAME, "panel_shift_waves", [("status", 1), ("end_at", 1)], {}),
    (config.PANEL_DB_NAME, "panel_activity_points", [("guild_id", 1), ("user_id", 1), ("voided", 1)], {}),
    (config.PANEL_DB_NAME, "panel_activity_points", [("guild_id", 1), ("awarded_at", -1)], {}),
    (config.PANEL_DB_NAME, "panel_inactivity_terminations", [("guild_id", 1), ("user_id", 1)], {}),
    (config.PANEL_DB_NAME, "panel_departments", [("main_guild_id", 1), ("created_at", 1)], {}),
    (config.PANEL_DB_NAME, "panel_departments", [("guild_id", 1)], {}),
    (
        config.PANEL_DB_NAME,
        "panel_department_shifts",
        [("department_id", 1), ("started_at", 1)],
        {},
    ),
    (
        config.PANEL_DB_NAME,
        "panel_department_shifts",
        [("department_id", 1), ("user_id", 1), ("ended_at", 1)],
        {},
    ),
    (config.PANEL_DB_NAME, "panel_department_members", [("department_id", 1)], {}),
    (
        config.PANEL_DB_NAME,
        "panel_department_records",
        [("department_id", 1), ("user_id", 1), ("issued_at", -1)],
        {},
    ),
    (
        config.PANEL_DB_NAME,
        "panel_department_records",
        [("department_id", 1), ("issued_at", -1)],
        {},
    ),
    (
        config.PANEL_DB_NAME,
        "panel_department_deployments",
        [("department_id", 1), ("started_at", -1)],
        {},
    ),
    (config.PANEL_DB_NAME, "panel_department_deployments", [("department_id", 1), ("ended_at", 1)], {}),
    (
        config.PANEL_DB_NAME,
        "panel_department_loas",
        [("department_id", 1), ("user_id", 1), ("status", 1)],
        {},
    ),
    (config.PANEL_DB_NAME, "panel_department_loas", [("status", 1), ("ends_at", 1)], {}),
]


async def ensure_indexes() -> None:
    """Best effort index creation.

    Runs detached so an unreachable database never delays startup, and stops at
    the first failure instead of waiting out a timeout per index.
    """
    if _client is None:
        return

    for db_name, name, keys, options in INDEXES:
        try:
            await database(db_name)[name].create_index(keys, **options)
        except Exception as exc:  # pragma: no cover - index creation is best effort
            logger.warning("Index creation stopped at %s.%s: %s", db_name, name, exc)
            return
