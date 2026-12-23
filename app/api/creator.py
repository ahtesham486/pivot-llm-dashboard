from fastapi import APIRouter, Request
from sqlalchemy import select

from app.api.deps import DB, CurrentUser, owned
from app.core.config import get_settings
from app.core.errors import AppError
from app.models.entities import AuditRun, Influencer, Questionnaire
from app.schemas.inputs import (
    DeepDiveInput,
    ForceRefreshInput,
    HandleInput,
    JobAccepted,
    LeaderSelectionInput,
    QuestionnaireInput,
    ReelsInput,
    RunView,
)
from app.schemas.responses import JobResponse
from app.services.queue import create_job, safe_dispatch

router = APIRouter()


def accepted(run):
    return JobAccepted(job_id=run.id, status=run.status)


@router.get("/questionnaire/schema", tags=["Questionnaire"])
async def questionnaire_schema():
    schema = QuestionnaireInput.model_json_schema()
    questions = []
    for key, value in schema["properties"].items():
        questions.append(
            {
                "id": key,
                "label": value.get("title", key),
                "type": value.get("type", "object"),
                "options": value.get("enum", value.get("items", {}).get("enum", [])),
                "required": key in schema.get("required", []),
                "schema": value,
            }
        )
    return {"questions": questions, "json_schema": schema}


@router.get("/questionnaire", tags=["Questionnaire"])
async def get_questionnaire(user: CurrentUser, db: DB):
    item = await db.scalar(select(Questionnaire).where(Questionnaire.user_id == user.id))
    return {"data": item.data if item else None}


@router.put("/questionnaire", tags=["Questionnaire"])
async def put_questionnaire(body: QuestionnaireInput, user: CurrentUser, db: DB, request: Request):
    # Commit the questionnaire and its memory outbox job atomically.
    job = await create_job(
        db,
        request.app.state.redis,
        user.id,
        "memory",
        {"questionnaire": body.model_dump(), "source": "questionnaire"},
        commit=False,
    )
    item = await db.scalar(select(Questionnaire).where(Questionnaire.user_id == user.id))
    if item:
        item.data = body.model_dump()
    else:
        db.add(Questionnaire(user_id=user.id, data=body.model_dump()))
    waiting = (
        await db.scalars(
            select(AuditRun).where(
                AuditRun.user_id == user.id, AuditRun.status == "waiting_questionnaire"
            )
        )
    ).all()
    for run in waiting:
        run.status = "queued"
    await db.commit()
    await safe_dispatch(request.app.state.redis, job)
    for run in waiting:
        await safe_dispatch(request.app.state.redis, run)
    return {"data": body.model_dump(), "memory_job_id": job.id}


@router.get("/influencers", tags=["Influencers"])
async def influencers(user: CurrentUser, db: DB, include_inactive: bool = False):
    from app.services.leaders import selected_leaders

    query = (
        select(Influencer).where(Influencer.user_id == user.id)
        if include_inactive
        else selected_leaders(user.id)
    )
    items = (await db.scalars(query)).all()
    # F086: leader identity stays hidden in creator-facing outputs.
    from app.services.completion_leaders import leader_alias, redact_creator_payload

    return await redact_creator_payload(
        db,
        user.id,
        [
            {"id": item.id, "alias": leader_alias(item.id), "profile": item.profile}
            for item in items
        ],
    )


@router.put(
    "/influencers/selection", response_model=JobAccepted, status_code=202, tags=["Influencers"]
)
async def select_influencers(
    body: LeaderSelectionInput, user: CurrentUser, db: DB, request: Request
):
    return accepted(
        await create_job(
            db, request.app.state.redis, user.id, "influencer_select", body.model_dump()
        )
    )


@router.post("/influencers", response_model=JobAccepted, status_code=202, tags=["Influencers"])
async def add_influencer(body: HandleInput, user: CurrentUser, db: DB, request: Request):
    return accepted(
        await create_job(
            db,
            request.app.state.redis,
            user.id,
            "influencer_add",
            {"username": body.username.lower()},
        )
    )


@router.delete("/influencers/{influencer_id}", status_code=204, tags=["Influencers"])
async def delete_influencer(influencer_id: str, user: CurrentUser, db: DB):
    await db.delete(await owned(db, Influencer, influencer_id, user.id))
    await db.commit()


@router.post(
    "/influencers/suggest", response_model=JobAccepted, status_code=202, tags=["Influencers"]
)
async def suggest(user: CurrentUser, db: DB, request: Request):
    if not get_settings().influencer_suggestions_enabled:
        raise AppError("FEATURE_DISABLED", "Influencer suggestions are disabled", 404)
    return accepted(await create_job(db, request.app.state.redis, user.id, "suggest"))


@router.post(
    "/influencers/{influencer_id}/analyze",
    response_model=JobAccepted,
    status_code=202,
    tags=["Influencers"],
)
async def analyze_influencer(
    influencer_id: str,
    user: CurrentUser,
    db: DB,
    request: Request,
    body: ForceRefreshInput = ForceRefreshInput(),
):
    item = await owned(db, Influencer, influencer_id, user.id)
    return accepted(
        await create_job(
            db,
            request.app.state.redis,
            user.id,
            "influencer",
            {"influencer_id": item.id, "force_refresh": body.force_refresh},
        )
    )


@router.post("/analysis/profile", response_model=JobAccepted, status_code=202, tags=["Analysis"])
async def profile(
    user: CurrentUser,
    db: DB,
    request: Request,
    body: ForceRefreshInput = ForceRefreshInput(),
):
    return accepted(
        await create_job(db, request.app.state.redis, user.id, "profile", body.model_dump())
    )


@router.post("/analysis/reels", response_model=JobAccepted, status_code=202, tags=["Analysis"])
async def reels(body: ReelsInput, user: CurrentUser, db: DB, request: Request):
    return accepted(
        await create_job(db, request.app.state.redis, user.id, "reels", body.model_dump())
    )


@router.get("/analysis/{job_id}", response_model=JobResponse, tags=["Analysis"])
async def job_status(job_id: str, user: CurrentUser, db: DB):
    from app.services.redaction import hide_leaders

    run = await owned(db, AuditRun, job_id, user.id)
    return {
        **RunView.model_validate(run).model_dump(),
        "result": await hide_leaders(db, user.id, run.context.get("result"))
        if run.status == "completed"
        else None,
    }


@router.post("/deep-dive", response_model=JobAccepted, status_code=202, tags=["Deep dive"])
async def deep_dive(body: DeepDiveInput, user: CurrentUser, db: DB, request: Request):
    return accepted(
        await create_job(db, request.app.state.redis, user.id, "deep_dive", body.model_dump())
    )


@router.get("/deep-dive/{job_id}", response_model=JobResponse, tags=["Deep dive"])
async def get_deep_dive(job_id: str, user: CurrentUser, db: DB):
    return await job_status(job_id, user, db)
