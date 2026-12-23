from fastapi import APIRouter, Request
from sqlalchemy import select

from app.api.deps import DB, CurrentUser, owned
from app.api.engine import Key, engine_job, mutation
from app.models.engine import BrandLead, Invoice
from app.schemas.commercial import (
    CampaignInput,
    CommunicationInput,
    InvoiceActionInput,
    InvoiceInput,
    LeadInput,
    LeadStageInput,
    PitchInput,
)
from app.schemas.commercial_views import CampaignView, CommunicationView, LeadList, LeadView
from app.schemas.inputs import JobAccepted
from app.schemas.missions import MissionPlanList, MissionPlanView, WeeklyMissionInput
from app.services.commercial import CommercialService
from app.services.entitlements import require_feature

router = APIRouter(prefix="/commercial", tags=["Brand Outreach"])


@router.post("/missions/weekly", response_model=MissionPlanView, status_code=201)
async def create_weekly_mission(
    body: WeeklyMissionInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.missions import create_plan

    await require_feature(db, user.id, "brand_outreach")
    return await mutation(
        request,
        db,
        user.id,
        "weekly_outreach_mission",
        key,
        body.model_dump(mode="json"),
        lambda: create_plan(db, user.id, body),
    )


@router.get("/missions/weekly", response_model=MissionPlanList)
async def weekly_missions(user: CurrentUser, db: DB):
    from app.models.engine import EngineEvent
    from app.services.missions import plan_view

    await require_feature(db, user.id, "brand_outreach")
    rows = (
        await db.scalars(
            select(EngineEvent)
            .where(EngineEvent.user_id == user.id, EngineEvent.kind == "weekly_outreach_mission")
            .order_by(EngineEvent.created_at.desc())
            .limit(12)
        )
    ).all()
    return {"plans": [await plan_view(db, user.id, row) for row in rows]}


@router.get("/missions/weekly/{mission_id}", response_model=MissionPlanView)
async def get_weekly_mission(mission_id: str, user: CurrentUser, db: DB):
    from app.core.errors import AppError
    from app.models.engine import EngineEvent
    from app.services.missions import plan_view

    await require_feature(db, user.id, "brand_outreach")
    row = await owned(db, EngineEvent, mission_id, user.id)
    if row.kind != "weekly_outreach_mission":
        raise AppError("NOT_FOUND", "Weekly outreach mission not found", 404)
    return await plan_view(db, user.id, row)


def lead_view(row):
    return {
        "id": row.id,
        "stage": row.stage,
        "data": row.data,
        "created_at": row.created_at.isoformat(),
    }


@router.get("/leads", response_model=LeadList)
async def leads(user: CurrentUser, db: DB):
    await require_feature(db, user.id, "brand_outreach")
    rows = (
        await db.scalars(
            select(BrandLead)
            .where(BrandLead.user_id == user.id)
            .order_by(BrandLead.created_at.desc())
            .limit(100)
        )
    ).all()
    return {"items": [lead_view(row) for row in rows]}


@router.post("/leads", status_code=201, response_model=LeadView)
async def create_lead(body: LeadInput, user: CurrentUser, db: DB, request: Request, key: Key):
    await require_feature(db, user.id, "brand_outreach")

    async def write():
        return lead_view(await CommercialService(db, user.id).create_lead(body))

    return await mutation(request, db, user.id, "lead:create", key, body.model_dump(), write)


@router.post("/leads/{lead_id}/stage", response_model=LeadView)
async def stage(
    lead_id: str, body: LeadStageInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    await require_feature(db, user.id, "brand_outreach")

    async def write():
        return lead_view(await CommercialService(db, user.id).change_stage(lead_id, body))

    return await mutation(
        request, db, user.id, f"lead:stage:{lead_id}", key, body.model_dump(), write
    )


@router.post("/leads/{lead_id}/communications", response_model=CommunicationView)
async def communication(
    lead_id: str, body: CommunicationInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    await require_feature(db, user.id, "brand_outreach")
    return await mutation(
        request,
        db,
        user.id,
        f"lead:comm:{lead_id}",
        key,
        body.model_dump(),
        lambda: CommercialService(db, user.id).communication(lead_id, body),
    )


@router.post("/leads/{lead_id}/campaigns", status_code=201, response_model=CampaignView)
async def campaign(
    lead_id: str, body: CampaignInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    await require_feature(db, user.id, "brand_outreach")

    async def write():
        row = await CommercialService(db, user.id).campaign(lead_id, body)
        return {"id": row.id, "lead_id": row.lead_id, "status": row.status, "data": row.data}

    return await mutation(
        request, db, user.id, f"campaign:{lead_id}", key, body.model_dump(), write
    )


@router.post("/leads/{lead_id}/pitch", status_code=202, response_model=JobAccepted)
async def pitch(
    lead_id: str, body: PitchInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    await require_feature(db, user.id, "brand_outreach")
    await owned(db, BrandLead, lead_id, user.id)
    return await engine_job(
        request,
        db,
        user.id,
        "brand_pitch",
        {"lead_id": lead_id, "instruction": body.instruction},
        key,
    )


@router.post("/invoices", status_code=201)
async def create_invoice(body: InvoiceInput, user: CurrentUser, db: DB, request: Request, key: Key):
    await require_feature(db, user.id, "brand_outreach")
    return await mutation(
        request,
        db,
        user.id,
        "invoice:create",
        key,
        body.model_dump(),
        lambda: CommercialService(db, user.id).create_invoice(body),
    )


@router.get("/invoices")
async def invoices(user: CurrentUser, db: DB):
    await require_feature(db, user.id, "brand_outreach")
    rows = (
        await db.scalars(
            select(Invoice)
            .where(Invoice.user_id == user.id)
            .order_by(Invoice.number.desc())
            .limit(100)
        )
    ).all()
    return {"items": [await CommercialService(db, user.id).view_invoice(row) for row in rows]}


@router.get("/invoices/{invoice_id}")
async def invoice(invoice_id: str, user: CurrentUser, db: DB):
    await require_feature(db, user.id, "brand_outreach")
    return await CommercialService(db, user.id).view_invoice(
        await owned(db, Invoice, invoice_id, user.id)
    )


@router.post("/invoices/{invoice_id}/actions")
async def invoice_action(
    invoice_id: str, body: InvoiceActionInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    await require_feature(db, user.id, "brand_outreach")
    return await mutation(
        request,
        db,
        user.id,
        f"invoice:action:{invoice_id}",
        key,
        body.model_dump(),
        lambda: CommercialService(db, user.id).invoice_action(invoice_id, body, key),
    )


@router.get("/revenue")
async def revenue(user: CurrentUser, db: DB):
    await require_feature(db, user.id, "brand_outreach")
    return await CommercialService(db, user.id).revenue()
