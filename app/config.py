from decouple import config


def _csv(value: str) -> list[str]:
    return [entry.strip() for entry in value.split(",") if entry.strip()]


BIND_HOST = config("BIND_HOST", default="0.0.0.0")
BIND_PORT = config("BIND_PORT", default=5000, cast=int)
CORS_ORIGINS = _csv(config("CORS_ORIGINS", default=""))

BACKEND_PUBLIC_URL = config("BACKEND_PUBLIC_URL", default="http://localhost:5000").rstrip("/")
FRONTEND_URL = config("FRONTEND_URL", default="http://localhost:5173").rstrip("/")

MONGO_URL = config("MONGO_URL", default="")
DB_NAME = config("DB_NAME", default="erm")
WHITELABEL_DB_NAME = config("WHITELABEL_DB_NAME", default="ERMProcessing")
PANEL_DB_NAME = config("PANEL_DB_NAME", default="UserIdentity")

DISCORD_CLIENT_ID = config("DISCORD_CLIENT_ID", default="")
DISCORD_CLIENT_SECRET = config("DISCORD_CLIENT_SECRET", default="")
DISCORD_BOT_TOKEN = config("DISCORD_BOT_TOKEN", default="")
DISCORD_REDIRECT_URI = config(
    "DISCORD_REDIRECT_URI", default=""
) or f"{BACKEND_PUBLIC_URL}/Auth/Discord/Callback"

BOT_API_URL = config("BOT_API_URL", default="").rstrip("/")
BOT_API_TOKEN = config("BOT_API_TOKEN", default="")

PANEL_STATIC_AUTH = config("PANEL_STATIC_AUTH", default="")
INTERNAL_API_AUTH = config("INTERNAL_API_AUTH", default="")

PRC_API_URL = config("PRC_API_URL", default="https://api.erlc.gg/v2").rstrip("/")
PRC_API_KEY = config("PRC_API_KEY", default="")

ROBLOX_COOKIE = config("ROBLOX_COOKIE", default="")

SESSION_TTL = config("SESSION_TTL", default=2592000, cast=int)

DISCORD_API = "https://discord.com/api/v10"
