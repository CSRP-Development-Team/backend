import logging
import mimetypes
import secrets

from fastapi import APIRouter, File, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from app import config
from app.core import db
from app.core.auth import CurrentUser
from app.core.util import new_id, now

logger = logging.getLogger(__name__)

router = APIRouter(tags=["files"])

UPLOAD_DIR = "uploads"
MAX_IMAGE = 5 * 1024 * 1024
MAX_VIDEO = 50 * 1024 * 1024


@router.post("/FileProxy/Upload")
async def upload(user: CurrentUser, file: UploadFile = File(...)):
    """Stores an upload and hands back a public https URL for the editor."""
    content_type = file.content_type or ""
    is_video = content_type.startswith("video/")

    if not content_type.startswith("image/") and not is_video:
        return JSONResponse(
            {"message": "Only image and video files can be uploaded."}, status_code=415
        )

    payload = await file.read()
    if len(payload) > (MAX_VIDEO if is_video else MAX_IMAGE):
        return JSONResponse(
            {
                "message": "Videos have to be smaller than 50MB."
                if is_video
                else "Images have to be smaller than 5MB."
            },
            status_code=413,
        )

    import os

    os.makedirs(UPLOAD_DIR, exist_ok=True)

    extension = mimetypes.guess_extension(content_type) or ".bin"
    name = f"{secrets.token_urlsafe(16)}{extension}"
    path = os.path.join(UPLOAD_DIR, name)

    with open(path, "wb") as handle:
        handle.write(payload)

    if db.available():
        await db.uploads_col().insert_one(
            {
                "_id": new_id(),
                "name": name,
                "content_type": content_type,
                "size": len(payload),
                "uploaded_by": user.discord_id,
                "uploaded_at": now(),
            }
        )

    return {"files": [{"url": f"{config.BACKEND_PUBLIC_URL}/FileProxy/{name}"}]}


@router.get("/FileProxy/{name}")
async def serve(name: str, download: str = Query(default="")):
    """Serves an upload, as a download when asked, under a name the caller chose.

    The stored name is random, so without one the saved file would be called
    something like `1aZ5LVOngePKKxAiSUg9RA.mp4`. The requested name is reduced
    to plain characters and always keeps the stored file's own extension, so it
    cannot pass itself off as another kind of file.
    """
    import os
    import re

    if "/" in name or "\\" in name or name.startswith("."):
        return JSONResponse({"message": "Not found."}, status_code=404)

    path = os.path.join(UPLOAD_DIR, name)
    if not os.path.isfile(path):
        return JSONResponse({"message": "Not found."}, status_code=404)

    if not download:
        return FileResponse(path)

    extension = os.path.splitext(name)[1].lower()
    stem = os.path.splitext(re.sub(r"[^\w .-]+", "", download).strip(" .")[:80])[0] or "proof"
    return FileResponse(path, filename=f"{stem}{extension}")
