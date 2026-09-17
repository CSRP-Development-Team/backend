import math
import re
import time
import uuid
from typing import Any, Iterable

from bson import ObjectId

SNOWFLAKE = re.compile(r"^\d{17,20}$")
DISCORD_EPOCH_MS = 1_420_070_400_000


def now() -> int:
    return int(time.time())


def text(value: Any, fallback: str = "") -> str:
    if isinstance(value, str) and value:
        return value
    return fallback


def num(value: Any, fallback: float = 0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return fallback
    return parsed if math.isfinite(parsed) else fallback


def integer(value: Any, fallback: int = 0) -> int:
    return int(num(value, fallback))


def boolean(value: Any) -> bool:
    return value is True


def rows(value: Any) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, dict)]


def is_snowflake(value: Any) -> bool:
    return bool(SNOWFLAKE.match(str(value or "")))


def snowflake(value: Any) -> str:
    single = str(value or "")
    return single if SNOWFLAKE.match(single) else ""


def snowflakes(value: Any) -> list[str]:
    if value is None:
        items: list[Any] = []
    elif isinstance(value, list):
        items = value
    else:
        items = [value]
    return [str(entry) for entry in items if SNOWFLAKE.match(str(entry))]


def as_int_ids(value: Any) -> list[int]:
    return [int(entry) for entry in snowflakes(value)]


def int_ids(value: Any) -> list[int]:
    """Every integer-like entry in `value`, whatever shape the setting is in.

    Settings written by the bot store role IDs as ints, as strings, or as a
    bare scalar rather than a list, so this stays deliberately permissive.
    """
    if value is None:
        items: list[Any] = []
    elif isinstance(value, list):
        items = value
    else:
        items = [value]

    parsed: list[int] = []
    for entry in items:
        try:
            parsed.append(int(str(entry).strip()))
        except (TypeError, ValueError):
            continue
    return parsed


def new_id() -> str:
    return str(uuid.uuid4())


def object_id(value: Any) -> ObjectId | None:
    try:
        return ObjectId(str(value))
    except Exception:
        return None


def doc_id(document: dict) -> str:
    return str(document.get("_id", ""))


def jsonable(value: Any) -> Any:
    """Recursively convert Mongo types into something FastAPI can serialise."""
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, dict):
        return {str(key): jsonable(entry) for key, entry in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(entry) for entry in value]
    return value


def chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


def before_snowflake(epoch_seconds: int) -> int:
    return max(0, epoch_seconds * 1000 - DISCORD_EPOCH_MS) << 22


def epoch_from_snowflake(value: Any) -> int:
    try:
        raw = int(value)
    except (TypeError, ValueError):
        return 0
    return int(((raw >> 22) + DISCORD_EPOCH_MS) / 1000)


def deep_merge(base: dict, patch: dict) -> dict:
    """Merge `patch` into a copy of `base`, recursing into nested mappings."""
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def dotted(patch: dict, prefix: str = "") -> dict[str, Any]:
    """Flatten a nested patch into Mongo dotted `$set` paths."""
    flat: dict[str, Any] = {}
    for key, value in patch.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            flat.update(dotted(value, f"{path}."))
        else:
            flat[path] = value
    return flat
