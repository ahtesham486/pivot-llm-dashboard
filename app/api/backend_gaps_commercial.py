"""Area C routes: commercial / settings / missing pages (prefix-less router).

Coordinator mounts this at ``/api/v1`` like the other routers. Brand pitch
send is hard-blocked by the service until explicit user approval, and even
then only records ``ready_to_send_by_user`` — nothing is ever auto-sent.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser
from app.services import backend_gaps_commercial as svc

router = APIRouter(tags=["Backend Gaps Commercial"])
AdminActor = Annotated[str, Depends(admin_access)]


class PitchDraftInput(BaseModel):
    brand: str | None = None
    lead_id: str | None = None
    contact: str | None = None
    subject: str | None = None
    body: str


class PitchReviewInput(BaseModel):
    decision: str
    body: str | None = None
    subject: str | None = None
    note: str | None = None


class LeadInput(BaseModel):
    brand: str
    contact: str | None = None
    contact_email: str | None = None
    status: str | None = None
    stage: str | None = None
    value_minor: int | None = None
    currency: str | None = None
    source: str | None = None
    notes: str | None = None


class LeadPatchInput(BaseModel):
    brand: str | None = None
    contact: str | None = None
    contact_email: str | None = None
    status: str | None = None
    stage: str | None = None
    value_minor: int | None = None
    currency: str | None = None
    source: str | None = None
    notes: str | None = None


class CommunicationInput(BaseModel):
    channel: str = "note"
    direction: str = "outbound"
    message: str


class LeadPitchInput(BaseModel):
    subject: str | None = None
    body: str


class InvoiceInput(BaseModel):
    brand: str | None = None
    lead_id: str | None = None
    status: str | None = None
    currency: str = "GBP"
    total_minor: int | None = Field(default=None, ge=0)
    due_date: date | None = None
    source: str = "brand_deal"
    line_items: list[dict] = Field(default_factory=list)
    notes: str | None = None


class InvoicePatchInput(BaseModel):
    brand: str | None = None
    status: str | None = None
    currency: str | None = None
    total_minor: int | None = Field(default=None, ge=0)
    due_date: date | None = None
    source: str | None = None
    line_items: list[dict] | None = None
    notes: str | None = None


class NotificationPrefsInput(BaseModel):
    email: bool | None = None
    in_app: bool | None = None
    weekly_report: bool | None = None
    invoice_reminders: bool | None = None
    brand_updates: bool | None = None


class PasswordResetRequestInput(BaseModel):
    email: str


class PasswordResetConfirmInput(BaseModel):
    token: str
    new_password: str


class ConsentInput(BaseModel):
    slug: str
    version: str | None = None
    accepted: bool = True


class WaitlistInput(BaseModel):
    email: str
    source: str = "landing"
    interest: str | None = None


class ReviewRequestInput(BaseModel):
    brand: str | None = None
    campaign_ref: str | None = None
    message: str | None = None


class DisputeInput(BaseModel):
    reason: str
    campaign_ref: str | None = None
    amount_minor: int | None = None
    currency: str = "GBP"


class NicheCorrectionInput(BaseModel):
    previous_niche: str | None = None
    corrected_niche: str
    reason: str | None = None


# ---------------------------------------------------------------- brand


@router.get("/brands/board")
async def brands_board(db: DB, user: CurrentUser, currency: str | None = None):
    return await svc.brand_board(db, user.id, currency)


@router.post("/brands/pitch-drafts/v2", status_code=201)
async def create_pitch_draft(db: DB, user: CurrentUser, body: PitchDraftInput):
    return await svc.create_pitch_draft(db, user.id, body.model_dump())


@router.post("/brands/pitch-drafts/v2/{draft_id}/review")
async def review_pitch_draft(db: DB, user: CurrentUser, draft_id: str, body: PitchReviewInput):
    return await svc.review_pitch_draft(db, user.id, draft_id, body.model_dump())


@router.post("/brands/pitch-drafts/v2/{draft_id}/send")
async def send_pitch_draft(db: DB, user: CurrentUser, draft_id: str):
    return await svc.send_pitch_draft(db, user.id, draft_id)


@router.get("/gate/upgrade-info")
async def gate_upgrade_info(db: DB, user: CurrentUser, feature: str = Query(...)):
    return await svc.gate_upgrade_info(db, feature)


# ---------------------------------------------------------------- leads v2


@router.post("/leads/v2", status_code=201)
async def create_lead(db: DB, user: CurrentUser, body: LeadInput):
    return await svc.create_lead(db, user.id, body.model_dump())


@router.get("/leads/v2")
async def list_leads(db: DB, user: CurrentUser, search: str | None = None,
                     status: str | None = None, limit: int = Query(50, ge=1, le=200),
                     offset: int = Query(0, ge=0)):
    return await svc.list_leads(db, user.id, search, status, limit, offset)


@router.get("/leads/v2/{lead_id}")
async def get_lead(db: DB, user: CurrentUser, lead_id: str):
    return await svc.get_lead(db, user.id, lead_id)


@router.patch("/leads/v2/{lead_id}")
async def patch_lead(db: DB, user: CurrentUser, lead_id: str, body: LeadPatchInput):
    return await svc.patch_lead(db, user.id, lead_id,
                                body.model_dump(exclude_unset=True))


@router.delete("/leads/v2/{lead_id}")
async def delete_lead(db: DB, user: CurrentUser, lead_id: str):
    return await svc.delete_lead(db, user.id, lead_id)


@router.get("/leads/v2/{lead_id}/communications")
async def list_communications(db: DB, user: CurrentUser, lead_id: str):
    return await svc.list_lead_communications(db, user.id, lead_id)


@router.post("/leads/v2/{lead_id}/communications", status_code=201)
async def add_communication(db: DB, user: CurrentUser, lead_id: str, body: CommunicationInput):
    return await svc.add_lead_communication(db, user.id, lead_id, body.model_dump())


@router.post("/leads/v2/{lead_id}/pitch-draft", status_code=201)
async def lead_pitch_draft(db: DB, user: CurrentUser, lead_id: str, body: LeadPitchInput):
    return await svc.lead_pitch_draft(db, user.id, lead_id, body.model_dump())


# ---------------------------------------------------------------- invoices v2


@router.get("/invoices/v2/summary")
async def invoice_summary(db: DB, user: CurrentUser):
    return await svc.invoice_summary(db, user.id)


@router.get("/invoices/v2")
async def list_invoices(db: DB, user: CurrentUser, status: str | None = None,
                        brand: str | None = None, date_from: date | None = None,
                        date_to: date | None = None, limit: int = Query(50, ge=1, le=200),
                        offset: int = Query(0, ge=0)):
    return await svc.list_invoices(db, user.id, status, brand, date_from, date_to,
                                   limit, offset)


@router.post("/invoices/v2", status_code=201)
async def create_invoice(db: DB, user: CurrentUser, body: InvoiceInput):
    return await svc.create_invoice(db, user.id, body.model_dump())


@router.patch("/invoices/v2/{invoice_id}")
async def patch_invoice(db: DB, user: CurrentUser, invoice_id: str, body: InvoicePatchInput):
    return await svc.patch_invoice(db, user.id, invoice_id,
                                   body.model_dump(exclude_unset=True))


@router.get("/invoices/v2/{invoice_id}/pdf")
async def invoice_pdf(db: DB, user: CurrentUser, invoice_id: str):
    return Response(content=await svc.invoice_pdf(db, user.id, invoice_id),
                    media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="invoice-{invoice_id}.pdf"'})


@router.post("/invoices/v2/{invoice_id}/remind")
async def remind_invoice(db: DB, user: CurrentUser, invoice_id: str):
    return await svc.remind_invoice(db, user.id, invoice_id)


# ---------------------------------------------------------------- revenue


@router.get("/revenue/v2")
async def revenue(db: DB, user: CurrentUser, date_from: date | None = Query(None, alias="from"),
                  date_to: date | None = Query(None, alias="to")):
    return await svc.revenue(db, user.id, date_from, date_to)


@router.get("/revenue/v2/forecast")
async def revenue_forecast(db: DB, user: CurrentUser, currency: str = "GBP"):
    return await svc.revenue_forecast(db, user.id, currency)


@router.get("/revenue/v2/export.csv")
async def revenue_export(db: DB, user: CurrentUser,
                         date_from: date | None = Query(None, alias="from"),
                         date_to: date | None = Query(None, alias="to")):
    return PlainTextResponse(await svc.revenue_csv(db, user.id, date_from, date_to),
                             media_type="text/csv")


# ---------------------------------------------------------------- notifications


@router.get("/notifications/preferences")
async def get_prefs(db: DB, user: CurrentUser):
    return await svc.get_notification_prefs(db, user.id)


@router.put("/notifications/preferences")
async def put_prefs(db: DB, user: CurrentUser, body: NotificationPrefsInput):
    return await svc.put_notification_prefs(db, user.id, body.model_dump(exclude_unset=True))


@router.get("/notifications/inbox")
async def inbox(db: DB, user: CurrentUser, unread_only: bool = False):
    return await svc.notification_inbox(db, user.id, unread_only)


@router.post("/notifications/test", status_code=201)
async def test_notification(db: DB, user: CurrentUser):
    return await svc.test_notification(db, user.id)


@router.post("/notifications/{notification_id}/read")
async def read_notification(db: DB, user: CurrentUser, notification_id: str):
    return await svc.mark_notification_read(db, user.id, notification_id)


# ---------------------------------------------------------------- password reset


@router.post("/auth/password-reset/request")
async def password_reset_request(db: DB, body: PasswordResetRequestInput):
    return await svc.request_password_reset(db, body.email)


@router.post("/auth/password-reset/confirm")
async def password_reset_confirm(db: DB, body: PasswordResetConfirmInput):
    return await svc.confirm_password_reset(db, body.token, body.new_password)


# ---------------------------------------------------------------- legal


@router.get("/legal/documents")
async def legal_documents():
    return svc.legal_documents()


@router.get("/legal/documents/{slug}")
async def legal_document(slug: str):
    return svc.legal_document(slug)


@router.post("/legal/consent", status_code=201)
async def legal_consent(db: DB, user: CurrentUser, body: ConsentInput):
    return await svc.record_consent(db, user.id, body.model_dump())


@router.get("/legal/data-deletion-status")
async def data_deletion_status(db: DB, user: CurrentUser):
    return await svc.data_deletion_status(db, user.id)


# ---------------------------------------------------------------- public


@router.get("/public/landing")
async def public_landing():
    return svc.landing_contract()


@router.get("/public/pricing")
async def public_pricing(db: DB):
    return await svc.pricing_contract(db)


@router.post("/public/waitlist", status_code=201)
async def public_waitlist(db: DB, body: WaitlistInput):
    return await svc.join_waitlist(db, body.model_dump())


# ---------------------------------------------------------------- admin


@router.get("/admin/sla-report")
async def admin_sla_report(db: DB, actor: AdminActor):
    return await svc.sla_report(db)


@router.get("/admin/failed-jobs")
async def admin_failed_jobs(db: DB, actor: AdminActor):
    return await svc.failed_jobs(db)


@router.post("/admin/jobs/{job_id}/manual-retry")
async def admin_manual_retry(db: DB, actor: AdminActor, job_id: str):
    return await svc.manual_retry(db, job_id, actor)


@router.get("/admin/cost-report")
async def admin_cost_report(db: DB, actor: AdminActor):
    return await svc.cost_report(db)


@router.get("/admin/acceptance-results")
async def admin_acceptance_results(db: DB, actor: AdminActor):
    return await svc.acceptance_results(db)


@router.get("/admin/session-contract")
async def admin_session_contract(actor: AdminActor):
    return svc.session_contract()


@router.get("/admin/leader-corpus-target")
async def admin_leader_corpus_target(db: DB, actor: AdminActor):
    return await svc.leader_corpus_target(db)


# ---------------------------------------------------------------- reports


@router.get("/reports/v2")
async def list_reports(db: DB, user: CurrentUser):
    return await svc.list_reports(db, user.id)


@router.post("/reports/v2/weekly/generate", status_code=201)
async def generate_weekly_report(db: DB, user: CurrentUser):
    return await svc.generate_weekly_report(db, user.id)


@router.get("/reports/v2/learning-loop")
async def learning_loop(db: DB, user: CurrentUser):
    return await svc.learning_loop_report(db, user.id)


@router.get("/reports/v2/confidence-progression")
async def confidence_progression(db: DB, user: CurrentUser):
    return await svc.confidence_progression(db, user.id)


@router.get("/reports/v2/{report_id}")
async def get_report(db: DB, user: CurrentUser, report_id: str):
    return await svc.get_report(db, user.id, report_id)


# ---------------------------------------------------------------- marketplace


@router.get("/marketplace/creator-contract")
async def marketplace_creator_contract(user: CurrentUser):
    return svc.marketplace_creator_contract()


@router.post("/marketplace/review-requests", status_code=201)
async def marketplace_review_request(db: DB, user: CurrentUser, body: ReviewRequestInput):
    return await svc.marketplace_review_request(db, user.id, body.model_dump())


@router.post("/marketplace/disputes", status_code=201)
async def marketplace_dispute(db: DB, user: CurrentUser, body: DisputeInput):
    return await svc.marketplace_dispute(db, user.id, body.model_dump())


@router.get("/marketplace/status-v2")
async def marketplace_status(user: CurrentUser):
    return svc.marketplace_status()


# ---------------------------------------------------------------- settings extras


@router.get("/platforms/registry-v2")
async def platform_registry(user: CurrentUser):
    return svc.platform_registry()


@router.post("/settings/niche-correction", status_code=201)
async def niche_correction(db: DB, user: CurrentUser, body: NicheCorrectionInput):
    return await svc.niche_correction(db, user.id, body.model_dump())


@router.get("/settings/deletion-receipt")
async def deletion_receipt(db: DB, user: CurrentUser):
    return await svc.deletion_receipt(db, user.id)
