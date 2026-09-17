import datetime
import logging

from fastapi import APIRouter, Body, Path
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import CurrentUser, Guild
from app.core.util import integer, jsonable, new_id, now, text
from app.services import botipc, discord
from app.routers.users import roblox_payload

logger = logging.getLogger(__name__)

router = APIRouter(tags=["applications"])

SECTION = "applications"


def _form(document: dict) -> dict:
    payload = jsonable(document)
    payload["id"] = str(payload.pop("_id", payload.get("id", "")))
    return payload


def _response(document: dict) -> dict:
    payload = jsonable(document)
    payload["responseID"] = str(payload.pop("_id", payload.get("responseID", "")))
    return payload


async def _is_reviewer(guild_id: str, user_id: str, form: dict) -> bool:
    member = await discord.get_member(guild_id, user_id)
    member_roles = {str(entry) for entry in (member or {}).get("roles", [])}
    editors = {str(entry) for entry in form.get("editorRoles") or []}
    return bool(editors & member_roles)


async def _reviewer_anywhere(guild_id: str, user_id: str) -> bool:
    member = await discord.get_member(guild_id, user_id)
    member_roles = {str(entry) for entry in (member or {}).get("roles", [])}
    if not member_roles:
        return False

    cursor = db.applications_col().find({"guildID": guild_id}, {"editorRoles": 1})
    async for document in cursor:
        if {str(entry) for entry in document.get("editorRoles") or []} & member_roles:
            return True
    return False


@router.get("/{guild_id}/GetAllApplications")
async def all_applications(context: Guild) -> dict:
    reviewer = await _reviewer_anywhere(context.guild_id, context.discord_id)

    cursor = db.applications_col().find({"guildID": context.guild_id})
    documents = await cursor.to_list(length=None)

    return {
        "applications": [_form(entry) for entry in documents],
        "isApplicationReviewer": reviewer,
        "hasApplicationAccess": reviewer or context.at_least(permissions.MANAGEMENT),
        "permissionLevel": context.level,
        "permissionName": {3: "Management", 2: "Administrator", 1: "Moderator"}.get(
            context.level, "Staff"
        ),
    }


@router.get("/{guild_id}/{application_id}/GetApplication")
async def get_application(context: Guild, application_id: str = Path()) -> dict:
    document = await db.applications_col().find_one(
        {"_id": application_id, "guildID": context.guild_id}
    )
    if not document:
        return JSONResponse({"message": "That application no longer exists."}, status_code=404)
    return _form(document)


@router.post("/{guild_id}/CreateApplication")
async def create_application(context: Guild, body: dict = Body(default_factory=dict)):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    identifier = new_id()
    document = {
        "_id": identifier,
        "id": identifier,
        "guildID": context.guild_id,
        "title": text(body.get("title"), "Untitled application")[:100],
        "description": text(body.get("description"))[:2000],
        "questions": [],
        "acceptingResponses": False,
        "created_at": now(),
        "created_by": context.discord_id,
    }
    await db.applications_col().insert_one(document)

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Created an application", f"/dashboard/{SECTION}", {"title": document["title"]},
    )
    return {"id": identifier}


@router.patch("/{guild_id}/{application_id}/SaveApplication")
async def save_application(context: Guild, application_id: str = Path(), body: dict = Body(default_factory=dict)):
    existing = await db.applications_col().find_one(
        {"_id": application_id, "guildID": context.guild_id}
    )
    if not existing:
        return JSONResponse({"message": "That application no longer exists."}, status_code=404)

    if not context.at_least(permissions.MANAGEMENT) and not await _is_reviewer(
        context.guild_id, context.discord_id, existing
    ):
        return JSONResponse({"message": "You cannot edit this application."}, status_code=403)

    patch = {key: value for key, value in body.items() if key not in ("_id", "id", "guildID")}
    patch["updated_at"] = now()

    await db.applications_col().update_one({"_id": application_id}, {"$set": patch})
    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Saved an application", f"/dashboard/{SECTION}", {"id": application_id},
    )
    return {"ok": True}


@router.delete("/{guild_id}/{application_id}/DeleteApplication")
async def delete_application(context: Guild, application_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    await db.applications_col().delete_one({"_id": application_id, "guildID": context.guild_id})
    await db.responses_col().delete_many({"applicationID": application_id})

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Deleted an application", f"/dashboard/{SECTION}", {"id": application_id},
    )
    return {"ok": True}


@router.get("/{guild_id}/{application_id}/GetAllResponses")
async def all_responses(context: Guild, application_id: str = Path()) -> dict:
    form = await db.applications_col().find_one(
        {"_id": application_id, "guildID": context.guild_id}
    )
    if not form:
        return JSONResponse({"message": "That application no longer exists."}, status_code=404)

    if not context.at_least(permissions.MANAGEMENT) and not await _is_reviewer(
        context.guild_id, context.discord_id, form
    ):
        return JSONResponse({"message": "You cannot review this application."}, status_code=403)

    cursor = db.responses_col().find({"applicationID": application_id}).sort("submittedAt", -1)
    documents = await cursor.to_list(length=None)
    return {"responses": [_response(entry) for entry in documents]}


@router.get("/{guild_id}/{application_id}/GetUserApplications")
async def user_responses(context: Guild, application_id: str = Path()) -> dict:
    cursor = db.responses_col().find(
        {"applicationID": application_id, "discordID": context.discord_id}
    ).sort("submittedAt", -1)
    documents = await cursor.to_list(length=None)
    return {"applications": [_response(entry) for entry in documents]}


@router.post("/{guild_id}/{application_id}/SubmitResponse")
async def submit_response(context: Guild, application_id: str = Path(), body: dict = Body(default_factory=dict)):
    form = await db.applications_col().find_one(
        {"_id": application_id, "guildID": context.guild_id}
    )
    if not form:
        return JSONResponse({"message": "That application no longer exists."}, status_code=404)
    if form.get("acceptingResponses") is not True:
        return JSONResponse({"message": "This application is closed."}, status_code=409)

    cooldown_days = integer(form.get("cooldown"))
    if cooldown_days:
        recent = await db.responses_col().find_one(
            {
                "applicationID": application_id,
                "discordID": context.discord_id,
                "submittedEpoch": {"$gte": now() - cooldown_days * 86_400},
            }
        )
        if recent:
            return JSONResponse(
                {"message": "You have applied too recently, try again later."}, status_code=429
            )

    max_responses = integer(form.get("maxResponses"))
    if max_responses:
        count = await db.responses_col().count_documents({"applicationID": application_id})
        if count >= max_responses:
            return JSONResponse({"message": "This application is full."}, status_code=409)

    answers = body.get("answers") if isinstance(body.get("answers"), dict) else body
    score = _grade(form, answers if isinstance(answers, dict) else {})

    identifier = new_id()
    document = {
        "_id": identifier,
        "responseID": identifier,
        "applicationID": application_id,
        "guildID": context.guild_id,
        "discordID": context.discord_id,
        "username": context.username,
        "avatar": context.user.avatar_url,
        "submittedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "submittedEpoch": now(),
        "reviewStatus": "unreviewed",
        "staged": form.get("stageResponses") is True,
        "reason": "",
        "comments": [],
        "responses": {
            "answers": answers if isinstance(answers, dict) else {},
            "score": score,
            "robloxData": await roblox_payload(context.discord_id),
        },
    }
    await db.responses_col().insert_one(document)

    await botipc.notify(
        "/notify_new_application",
        {
            "guild_id": int(context.guild_id),
            "application_id": application_id,
            "response_id": identifier,
            "user_id": int(context.discord_id),
            "ApplicationName": text(form.get("title")),
        },
    )

    return {"ok": True, "responseID": identifier}


def _grade(form: dict, answers: dict) -> dict | None:
    """Auto-mark multiple choice answers when scoring is enabled on the form."""
    scoring = form.get("scoring") or {}
    if scoring.get("enabled") is not True:
        return None

    per_question = scoring.get("questions") or {}
    marks: dict[str, dict] = {}
    total = 0
    maximum = 0

    for question in form.get("questions") or []:
        question_id = str(question.get("id", ""))
        entry = per_question.get(question_id) or {}
        worth = integer(entry.get("points", scoring.get("defaultPoints", 1)))
        maximum += worth

        correct = [str(value) for value in entry.get("correct") or []]
        if not correct:
            marks[question_id] = {"earned": 0, "worth": worth}
            continue

        given = answers.get(question_id)
        given_list = [str(value) for value in given] if isinstance(given, list) else [str(given or "")]
        earned = worth if sorted(given_list) == sorted(correct) else 0

        total += earned
        marks[question_id] = {"earned": earned, "worth": worth}

    minimum = integer(scoring.get("minimumPoints"))
    return {"total": total, "max": maximum, "passed": total >= minimum, "marks": marks}


async def _review(context: Guild, response_id: str, status: str, body: dict):
    document = await db.responses_col().find_one(
        {"_id": response_id, "guildID": context.guild_id}
    )
    if not document:
        return JSONResponse({"message": "That response no longer exists."}, status_code=404)

    form = await db.applications_col().find_one({"_id": document.get("applicationID")}) or {}
    if not context.at_least(permissions.MANAGEMENT) and not await _is_reviewer(
        context.guild_id, context.discord_id, form
    ):
        return JSONResponse({"message": "You cannot review this application."}, status_code=403)

    staged = body.get("staged") is True
    await db.responses_col().update_one(
        {"_id": response_id},
        {
            "$set": {
                "reviewStatus": status,
                "reason": text(body.get("reason"))[:2000],
                "staged": staged,
                "reviewedBy": {
                    "discordID": context.discord_id,
                    "username": context.username,
                    "avatar": context.user.avatar_url,
                },
                "reviewedAt": now(),
            }
        },
    )

    if not staged:
        await botipc.notify(
            "/approve_application" if status == "approved" else "/deny_application",
            {
                "guild_id": int(context.guild_id),
                "application_id": document.get("applicationID"),
                "response_id": response_id,
                "user_id": int(document.get("discordID", 0)),
                "reason": text(body.get("reason")),
            },
        )

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        f"{status.capitalize()} an application response", f"/dashboard/{SECTION}",
        {"response_id": response_id},
    )
    return {"ok": True}


@router.post("/{guild_id}/{response_id}/ApproveApplication")
async def approve_response(context: Guild, response_id: str = Path(), body: dict = Body(default_factory=dict)):
    return await _review(context, response_id, "approved", body)


@router.post("/{guild_id}/{response_id}/DenyApplication")
async def deny_response(context: Guild, response_id: str = Path(), body: dict = Body(default_factory=dict)):
    return await _review(context, response_id, "denied", body)


@router.post("/{guild_id}/{response_id}/AddComment")
async def add_comment(context: Guild, response_id: str = Path(), body: dict = Body(default_factory=dict)):
    content = text(body.get("content")).strip()[:2000]
    if not content:
        return JSONResponse({"message": "Write a comment first."}, status_code=400)

    comment = {
        "id": new_id(),
        "discordID": context.discord_id,
        "username": context.username,
        "avatar": context.user.avatar_url,
        "content": content,
        "sentAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    result = await db.responses_col().update_one(
        {"_id": response_id, "guildID": context.guild_id}, {"$push": {"comments": comment}}
    )
    if not result.matched_count:
        return JSONResponse({"message": "That response no longer exists."}, status_code=404)

    return {"ok": True, "comment": comment}


@router.delete("/{guild_id}/{response_id}/DeleteResponse")
async def delete_response(context: Guild, response_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    await db.responses_col().delete_one({"_id": response_id, "guildID": context.guild_id})
    return {"ok": True}


@router.post("/{guild_id}/{application_id}/UnstageAllResponses")
async def unstage_responses(context: Guild, application_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    cursor = db.responses_col().find(
        {"applicationID": application_id, "guildID": context.guild_id, "staged": True}
    )
    published = 0

    async for document in cursor:
        status = text(document.get("reviewStatus"))
        if status not in ("approved", "denied"):
            continue

        await botipc.notify(
            "/approve_application" if status == "approved" else "/deny_application",
            {
                "guild_id": int(context.guild_id),
                "application_id": application_id,
                "response_id": str(document["_id"]),
                "user_id": int(document.get("discordID", 0)),
                "reason": text(document.get("reason")),
            },
        )
        published += 1

    await db.responses_col().update_many(
        {"applicationID": application_id, "guildID": context.guild_id},
        {"$set": {"staged": False}},
    )

    await record(
        context.guild_id, context.discord_id, context.username, context.level,
        "Published staged application results", f"/dashboard/{SECTION}",
        {"application_id": application_id, "published": published},
    )
    return {"ok": True, "published": published}
