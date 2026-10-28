import datetime
import logging
import time

from fastapi import APIRouter, Body, Path
from fastapi.responses import JSONResponse

from app.core import db, permissions
from app.core.audit import record
from app.core.auth import CurrentUser, Guild, Member
from app.core.util import integer, jsonable, new_id, now, text
from app.services import botipc, discord, prc
from app.routers.users import roblox_payload

logger = logging.getLogger(__name__)

router = APIRouter(tags=["applications"])

SECTION = "applications"
HISTORY_LIMIT = 2000


def _form(document: dict) -> dict:
    payload = jsonable(document)
    payload["id"] = str(payload.pop("_id", payload.get("id", "")))
    return payload


# What an applicant never needs: the answer key, how the form is scored, and
# where its results and alerts go. Scoring happens here on submit, so none of
# it has to leave the server for somebody filling the form in.
_APPLICANT_HIDDEN_LISTS = (
    "alertRoles",
    "editorRoles",
    "rolesAddedOnApproval",
    "rolesRemovedOnApproval",
    "rolesRemovedOnDenial",
    "acceptPresets",
    "denyPresets",
)


def _applicant_form(document: dict) -> dict:
    payload = _form(document)

    for question in payload.get("questions") or []:
        if isinstance(question, dict):
            question["correct"] = []
            question["points"] = 0
            question.pop("selectionArea", None)

    scoring = payload.get("scoring")
    if isinstance(scoring, dict):
        scoring["defaultPoints"] = 0
        scoring["minimumPoints"] = 0

    for key in _APPLICANT_HIDDEN_LISTS:
        payload[key] = []
    payload["resultsChannel"] = ""
    payload["alertChannel"] = ""
    payload.pop("decisionEmbeds", None)
    return payload


def _account_age_days(discord_id: str) -> float:
    try:
        created = ((int(discord_id) >> 22) + 1_420_070_400_000) / 1000
    except ValueError:
        return float("inf")
    return (time.time() - created) / 86_400


async def _refusal(context, form: dict, application_id: str) -> str:
    """Why this person may not submit, or an empty string if they may.

    The apply page checks all of this first to show a proper explanation, but
    anybody can submit straight to this route, so the checks have to hold
    here as well. They mirror the page's order and conditions exactly.
    """
    required = {str(role) for role in form.get("requiredRoles") or []}
    blacklisted = {str(role) for role in form.get("blacklistedRoles") or []}
    if required or blacklisted:
        member = await discord.get_member(context.guild_id, context.discord_id)
        if not member:
            return "You have to be in the server to apply."
        held = {str(role) for role in member.get("roles") or []}
        if required and not required & held:
            return "You are missing a role this form requires."
        if blacklisted & held:
            return "You have a role that cannot apply to this form."

    minimum_age = integer(form.get("minimumAccountAge"))
    if minimum_age and _account_age_days(context.discord_id) < minimum_age:
        return f"Your Discord account has to be at least {minimum_age} days old to apply."

    if form.get("robloxRequired") is True:
        link = await db.oauth2_col().find_one({"discord_id": int(context.discord_id)})
        roblox_id = (link or {}).get("roblox_id")
        if not roblox_id:
            return "This form needs a linked ROBLOX account."

        if form.get("isBanAppeal") is True:
            status, bans = await prc.bans(context.guild_id)
            if status != 200:
                return "Your ban could not be checked right now, try again shortly."
            if str(roblox_id) not in {str(key) for key in (bans or {})}:
                return "This is a ban appeal and there is no active ban on your ROBLOX account."

        max_logs = integer(form.get("maxLogs"))
        if max_logs:
            logs = await db.punishments_col().count_documents(
                {"Guild": int(context.guild_id), "UserID": int(roblox_id)}
            )
            if logs > max_logs:
                return f"This form only accepts applicants with {max_logs} logs or fewer."

    pending = await db.responses_col().find_one(
        {
            "applicationID": application_id,
            "discordID": context.discord_id,
            "$or": [{"staged": True}, {"reviewStatus": "unreviewed"}],
        }
    )
    if pending:
        return "Your last application is still waiting on a decision."

    return ""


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


async def _reviewable_forms(context, documents: list[dict]) -> list[dict]:
    if context.at_least(permissions.MANAGEMENT):
        return documents
    member = await discord.get_member(context.guild_id, context.discord_id)
    member_roles = {str(entry) for entry in (member or {}).get("roles", [])}
    return [
        document
        for document in documents
        if {str(entry) for entry in document.get("editorRoles") or []} & member_roles
    ]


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
async def get_application(context: Member, application_id: str = Path()) -> dict:
    document = await db.applications_col().find_one(
        {"_id": application_id, "guildID": context.guild_id}
    )
    if not document:
        return JSONResponse({"message": "That application no longer exists."}, status_code=404)

    # Community members fill forms in too, so they are let through, but they
    # get the form without its answer key.
    if context.has_access:
        return _form(document)
    return _applicant_form(document)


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


@router.get("/{guild_id}/ApplicationHistory")
async def application_history(context: Guild) -> dict:
    """Every response to the forms this person may review, latest first, with
    the decision, the reason, who made it and the reviewers' comments."""
    cursor = db.applications_col().find({"guildID": context.guild_id}, {"editorRoles": 1})
    forms = await _reviewable_forms(context, await cursor.to_list(length=None))
    if not forms:
        return {"responses": []}

    cursor = (
        db.responses_col()
        .find({"guildID": context.guild_id, "applicationID": {"$in": [str(form["_id"]) for form in forms]}})
        .sort("submittedEpoch", -1)
    )
    documents = await cursor.to_list(length=HISTORY_LIMIT)
    return {"responses": [_response(entry) for entry in documents]}


@router.get("/{guild_id}/{application_id}/GetUserApplications")
async def user_responses(context: Member, application_id: str = Path()) -> dict:
    cursor = db.responses_col().find(
        {"applicationID": application_id, "discordID": context.discord_id}
    ).sort("submittedAt", -1)
    documents = await cursor.to_list(length=None)
    return {"applications": [_response(entry) for entry in documents]}


@router.post("/{guild_id}/{application_id}/SubmitResponse")
async def submit_response(context: Member, application_id: str = Path(), body: dict = Body(default_factory=dict)):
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

    # How many times one person can apply, as the setting describes it.
    # Counting everybody's responses closed the form to all applicants once
    # that many people had applied between them.
    max_responses = integer(form.get("maxResponses"))
    if max_responses:
        count = await db.responses_col().count_documents(
            {"applicationID": application_id, "discordID": context.discord_id}
        )
        if count >= max_responses:
            return JSONResponse(
                {"message": "You have submitted the maximum number of responses for this form."},
                status_code=409,
            )

    refusal = await _refusal(context, form, application_id)
    if refusal:
        return JSONResponse({"message": refusal}, status_code=403)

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

    alert_channel = text(form.get("alertChannel"))
    if alert_channel.isdigit():
        await botipc.notify(
            "/notify_new_application",
            {
                "guild_id": int(context.guild_id),
                "channel_id": int(alert_channel),
                "user_id": int(context.discord_id),
                "application_name": text(form.get("title")),
                "ping_roles": [str(role) for role in form.get("alertRoles") or []],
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


def _decision(form: dict, document: dict, status: str, reason: str) -> tuple[str, dict]:
    """The bot route and the body it reads to DM the applicant and change their roles."""
    approved = status == "approved"
    embeds = form.get("decisionEmbeds") if isinstance(form.get("decisionEmbeds"), dict) else {}
    return "/approve_application" if approved else "/deny_application", {
        "user": int(document.get("discordID", 0)),
        "guild": int(document.get("guildID", 0)),
        "roles": [str(role) for role in form.get("rolesAddedOnApproval") or []] if approved else [],
        "remove_roles": [
            str(role) for role in form.get("rolesRemovedOnApproval" if approved else "rolesRemovedOnDenial") or []
        ],
        "submitted": integer(document.get("submittedEpoch"), now()),
        "note": reason or "Not provided.",
        "application_name": text(form.get("title")),
        "message": embeds.get("acceptDM" if approved else "denyDM") or None,
    }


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
        await botipc.notify(*_decision(form, document, status, text(body.get("reason"))[:2000]))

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

    document = await db.responses_col().find_one_and_delete({"_id": response_id, "guildID": context.guild_id})
    if document:
        await record(
            context.guild_id, context.discord_id, context.username, context.level,
            "Deleted an application response", f"/dashboard/{SECTION}",
            {
                "response_id": response_id,
                "application_id": text(document.get("applicationID")),
                "applicant": text(document.get("discordID")),
                "status": text(document.get("reviewStatus")),
            },
        )
    return {"ok": True}


@router.post("/{guild_id}/{application_id}/UnstageAllResponses")
async def unstage_responses(context: Guild, application_id: str = Path()):
    context.require(permissions.MANAGEMENT, permissions.manage_key(SECTION))

    form = await db.applications_col().find_one({"_id": application_id, "guildID": context.guild_id}) or {}
    cursor = db.responses_col().find(
        {"applicationID": application_id, "guildID": context.guild_id, "staged": True}
    )
    published = 0

    async for document in cursor:
        status = text(document.get("reviewStatus"))
        if status not in ("approved", "denied"):
            continue

        await botipc.notify(*_decision(form, document, status, text(document.get("reason"))))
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
