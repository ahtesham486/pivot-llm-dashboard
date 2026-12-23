import asyncio
import json
from typing import Literal

from arq.jobs import Job
from fastapi import APIRouter, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select

from app.api.creator import accepted
from app.api.deps import DB, CurrentUser, owned
from app.core.errors import AppError
from app.db.session import Session
from app.models.entities import AuditResult, AuditRun, ContentIdea, Influencer, Questionnaire
from app.schemas.inputs import (
    AuditAccepted,
    AuditInput,
    JobAccepted,
    RegenerateInput,
    RunView,
)
from app.schemas.responses import AuditResponse
from app.services.queue import create_job

router = APIRouter(tags=["Audits"])


@router.post("/audits", response_model=AuditAccepted, status_code=202)
async def create_audit(
    user: CurrentUser, db: DB, request: Request, body: AuditInput = AuditInput()
):
    missing = []
    if not await db.scalar(select(Influencer.id).where(Influencer.user_id == user.id)):
        missing.append("influencers")
    if not body.wait_for_questionnaire and not await db.scalar(
        select(Questionnaire.id).where(Questionnaire.user_id == user.id)
    ):
        missing.append("questionnaire")
    if missing:
        raise AppError(
            "PREREQUISITES_MISSING",
            "Complete required setup before starting an audit",
            422,
            missing=missing,
        )
    run = await create_job(
        db,
        request.app.state.redis,
        user.id,
        "audit",
        {
            "wait_for_questionnaire": body.wait_for_questionnaire,
            "force_refresh": body.force_refresh,
        },
    )
    return AuditAccepted(audit_id=run.id, status=run.status)


@router.get("/audits", response_model=list[RunView])
async def list_audits(
    user: CurrentUser, db: DB, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)
):
    return (
        await db.scalars(
            select(AuditRun)
            .where(AuditRun.user_id == user.id, AuditRun.kind == "audit")
            .order_by(AuditRun.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()


@router.get("/audits/{audit_id}", response_model=RunView)
async def get_audit(audit_id: str, user: CurrentUser, db: DB):
    return await owned(db, AuditRun, audit_id, user.id)


@router.get("/audits/{audit_id}/result", response_model=AuditResponse)
async def get_result(audit_id: str, user: CurrentUser, db: DB):
    from app.services.redaction import hide_leaders

    run = await owned(db, AuditRun, audit_id, user.id)
    if run.status == "cancelled":
        raise AppError("CANCELLED", "Audit was cancelled", 409)
    result = await db.scalar(select(AuditResult).where(AuditResult.run_id == run.id))
    if not result:
        raise AppError("RESULT_NOT_READY", "Audit result is not ready", 409)
    ideas = (
        await db.scalars(
            select(ContentIdea).where(ContentIdea.run_id == run.id).order_by(ContentIdea.position)
        )
    ).all()
    return {
        "audit_id": run.id,
        "audit": await hide_leaders(db, user.id, result.data),
        "content_idea_ids": [idea.id for idea in ideas],
    }


@router.post("/audits/{audit_id}/cancel", response_model=RunView)
async def cancel(audit_id: str, user: CurrentUser, db: DB, request: Request):
    run = await owned(db, AuditRun, audit_id, user.id)
    await db.refresh(run, with_for_update=True)
    active_ids = [
        f"{run.id}:{key}:{value.get('attempts', 1) - 1}"
        for key, value in run.steps.items()
        if value["status"] == "running"
    ]
    if run.status not in {"completed", "failed", "cancelled"}:
        run.status = "cancelled"
        run.steps = {
            k: {**v, "status": "cancelled"} if v["status"] != "completed" else v
            for k, v in run.steps.items()
        }
        await db.commit()
        for job_id in active_ids:
            try:
                await Job(job_id, request.app.state.redis).abort(timeout=1)
            except (TimeoutError, ConnectionError):
                pass  # DB cancellation is authoritative even if Redis is unavailable.
    return run


@router.get("/audits/{audit_id}/stream", response_class=StreamingResponse)
async def stream(audit_id: str, user: CurrentUser, db: DB, request: Request):
    await owned(db, AuditRun, audit_id, user.id)
    user_id = user.id

    async def events():
        previous = None
        # Bounded connections; clients reconnect with their current access token.
        for _ in range(120):
            if await request.is_disconnected():
                break
            async with Session() as session:
                run = await session.scalar(
                    select(AuditRun).where(AuditRun.id == audit_id, AuditRun.user_id == user_id)
                )
                if not run:
                    yield "event: deleted\ndata: {}\n\n"
                    break
                payload = RunView.model_validate(run).model_dump_json()
                terminal = run.status in {"completed", "failed", "cancelled"}
            if payload != previous:
                yield f"event: progress\ndata: {payload}\n\n"
                previous = payload
            else:
                yield ": heartbeat\n\n"
            if terminal:
                break
            await asyncio.sleep(2)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/audits/{audit_id}/export")
async def export(audit_id: str, user: CurrentUser, db: DB, format: Literal["json", "md"] = "json"):
    result = await get_result(audit_id, user, db)
    if format == "json":
        content, media = json.dumps(result, ensure_ascii=False, indent=2), "application/json"
    else:
        audit = result["audit"]
        lines = [
            "# Instagram Creator Audit",
            "",
            f"Score: {audit['summary']['score']}/100",
            "",
            audit["summary"]["assessment"]["text"],
            "",
        ]
        for section in (
            "strengths",
            "weaknesses",
            "opportunities",
            "quick_wins",
            "influencer_insights",
        ):
            lines.extend([f"## {section.replace('_', ' ').title()}", ""])
            for finding in audit[section]:
                lines.extend(
                    [f"- {finding['text']}", "  Evidence: " + "; ".join(finding["evidence"])]
                )
            lines.append("")
        lines.extend(
            [
                "## Full audit and ready-to-shoot scripts",
                "",
                "```json",
                json.dumps(audit, ensure_ascii=False, indent=2),
                "```",
            ]
        )
        content, media = "\n".join(lines), "text/markdown"
    return Response(
        content,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="audit-{audit_id}.{format}"'},
    )


@router.post("/content-ideas/{idea_id}/regenerate", response_model=JobAccepted, status_code=202)
async def regenerate(
    idea_id: str, body: RegenerateInput, user: CurrentUser, db: DB, request: Request
):
    await owned(db, ContentIdea, idea_id, user.id)
    return accepted(
        await create_job(
            db,
            request.app.state.redis,
            user.id,
            "regenerate",
            {"idea_id": idea_id, **body.model_dump()},
        )
    )
