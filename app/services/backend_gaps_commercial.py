"""Area C backend-gap contracts: commercial, settings and missing pages.

Additive only. Persistence reuses existing tables: ``BrandLead`` /
``Campaign`` / ``Invoice`` for commercial objects and the generic
``CompletionRecord`` / ``AdminCompletionRecord`` tables (kinds namespaced
``bgc_*``) for everything else. No new tables, no fabricated metrics:
empty evidence is reported as an explicit honest state.

Hard client rule: a brand pitch is NEVER auto-sent. The send endpoint is
blocked with 403 ``PITCH_AUTO_SEND_DISABLED`` until the user has reviewed,
edited and explicitly approved the draft, and even then it only records
``ready_to_send_by_user`` — no email/outreach leaves this service.
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import secrets
import smtplib
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage

from sqlalchemy import func, select

from app.core.errors import AppError
from app.core.security import passwords
from app.models.completion import AdminCompletionRecord, CompletionRecord
from app.models.engine import BrandLead, Campaign, Invoice
from app.models.entities import User, now
from app.models.platform import LeaderProfile, SubscriptionPlan

# ---------------------------------------------------------------- helpers


def _iso(value):
    return value.isoformat() if isinstance(value, (datetime, date)) else value


def _norm(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().casefold())


async def _records(db, user_id, kind, status=None):
    stmt = select(CompletionRecord).where(
        CompletionRecord.user_id == user_id, CompletionRecord.kind == kind
    )
    if status:
        stmt = stmt.where(CompletionRecord.status == status)
    rows = (await db.scalars(stmt.order_by(CompletionRecord.created_at.desc()))).all()
    return list(rows)


async def _admin_records(db, kind):
    rows = (
        await db.scalars(
            select(AdminCompletionRecord)
            .where(AdminCompletionRecord.kind == kind)
            .order_by(AdminCompletionRecord.created_at.desc())
        )
    ).all()
    return list(rows)


async def _add(db, user_id, kind, key="", status="active", payload=None, origin="creator_owned"):
    row = CompletionRecord(
        user_id=user_id, kind=kind, key=key, status=status, origin=origin,
        payload=payload or {},
    )
    db.add(row)
    await db.flush()
    return row


async def _add_admin(db, kind, key="", status="active", payload=None):
    row = AdminCompletionRecord(
        kind=kind, key=key, status=status, origin="system", payload=payload or {}
    )
    db.add(row)
    await db.flush()
    return row


def _view(row) -> dict:
    return {
        "id": row.id,
        "kind": row.kind,
        "key": row.key,
        "status": row.status,
        "origin": row.origin,
        "created_at": _iso(row.created_at),
        **(row.payload or {}),
    }


async def _owned_record(db, user_id, kind, record_id):
    row = await db.get(CompletionRecord, record_id)
    if row is None or row.user_id != user_id or row.kind != kind:
        raise AppError("NOT_FOUND", "Resource not found", 404)
    return row


def _smtp_configured() -> bool:
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_FROM"))


def _send_email(to: str, subject: str, body: str) -> bool:
    """Best-effort SMTP send; only called when SMTP env is configured."""
    msg = EmailMessage()
    msg["From"] = os.environ["SMTP_FROM"]
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    port = int(os.environ.get("SMTP_PORT", "587"))
    with smtplib.SMTP(os.environ["SMTP_HOST"], port, timeout=10) as smtp:
        if os.environ.get("SMTP_TLS", "1") == "1":
            smtp.starttls()
        if os.environ.get("SMTP_USERNAME"):
            smtp.login(os.environ["SMTP_USERNAME"], os.environ.get("SMTP_PASSWORD", ""))
        smtp.send_message(msg)
    return True


# ---------------------------------------------------------------- brand board / pitch


def _lead_view(lead: BrandLead) -> dict:
    data = lead.data or {}
    return {
        "id": lead.id,
        "brand": data.get("brand") or lead.brand_key,
        "brand_key": lead.brand_key,
        "contact": data.get("contact"),
        "contact_email": data.get("contact_email"),
        "status": lead.stage,
        "stage": lead.stage,
        "value_minor": data.get("value_minor"),
        "currency": data.get("currency"),
        "source": data.get("source"),
        "notes": data.get("notes"),
        "created_at": _iso(lead.created_at),
        "data": data,
    }


async def brand_board(db, user_id, currency: str | None = None) -> dict:
    leads = list(
        (await db.scalars(select(BrandLead).where(BrandLead.user_id == user_id))).all()
    )
    campaigns = list(
        (await db.scalars(select(Campaign).where(Campaign.user_id == user_id))).all()
    )
    invoices = list(
        (await db.scalars(select(Invoice).where(Invoice.user_id == user_id))).all()
    )
    if currency:
        currency = currency.upper()
        invoices = [i for i in invoices if i.currency == currency]
    pipeline = [lead for lead in leads if lead.stage not in {"won", "lost", "active"}]
    won = [lead for lead in leads if lead.stage == "won"]
    active_campaigns = [c for c in campaigns if c.status in {"active", "in_progress", "live"}]
    deliverables = []
    for campaign in campaigns:
        for item in (campaign.data or {}).get("deliverables", []) or []:
            deliverables.append({"campaign_id": campaign.id, **(item if isinstance(item, dict) else {"title": item})})
    deliverable_records = await _records(db, user_id, "bgc_deliverable")
    deliverables.extend(_view(r) for r in deliverable_records)
    totals: dict[str, dict] = defaultdict(lambda: {"invoiced_minor": 0, "paid_minor": 0, "outstanding_minor": 0})
    for inv in invoices:
        bucket = totals[inv.currency]
        bucket["invoiced_minor"] += inv.total_minor
        if inv.status == "paid":
            bucket["paid_minor"] += inv.total_minor
        elif inv.status not in {"draft", "void", "cancelled"}:
            bucket["outstanding_minor"] += inv.total_minor
    return {
        "currency_filter": currency,
        "pipeline": {"count": len(pipeline), "by_stage": dict(Counter(lead.stage for lead in pipeline)),
                     "items": [_lead_view(lead) for lead in pipeline]},
        "won": {"count": len(won), "items": [_lead_view(lead) for lead in won]},
        "active": {"campaigns": len(active_campaigns),
                   "items": [{"id": c.id, "lead_id": c.lead_id, "status": c.status,
                              "data": c.data or {}} for c in active_campaigns]},
        "deliverables": {"count": len(deliverables), "items": deliverables,
                         "by_status": dict(Counter(str(d.get("status", "unknown")) for d in deliverables))},
        "totals_by_currency": dict(totals),
        "evidence": "aggregated_from_records" if (leads or campaigns or invoices) else "no_records_yet",
    }


async def create_pitch_draft(db, user_id, body: dict) -> dict:
    if not (body.get("body") or "").strip():
        raise AppError("PITCH_BODY_REQUIRED", "Pitch draft body is required", 422)
    row = await _add(db, user_id, "bgc_pitch_draft", key=body.get("lead_id") or "",
                     status="draft", origin="brand",
                     payload={
                         "brand": body.get("brand"), "lead_id": body.get("lead_id"),
                         "contact": body.get("contact"), "subject": body.get("subject"),
                         "body": body["body"], "review_status": "pending_review",
                         "auto_send": False,
                         "gate": "review_edit_explicit_approval_required",
                     })
    await db.commit()
    return _view(row)


async def review_pitch_draft(db, user_id, draft_id, body: dict) -> dict:
    row = await _owned_record(db, user_id, "bgc_pitch_draft", draft_id)
    decision = body.get("decision")
    if decision not in {"approve", "reject", "edit"}:
        raise AppError("REVIEW_DECISION_INVALID", "decision must be approve, reject or edit", 422)
    payload = dict(row.payload or {})
    if body.get("body") is not None:
        payload["body"] = body["body"]
        payload["edited_by_user"] = True
    if body.get("subject") is not None:
        payload["subject"] = body["subject"]
    if decision == "approve":
        if not (payload.get("body") or "").strip():
            raise AppError("PITCH_BODY_REQUIRED", "Cannot approve an empty pitch", 422)
        payload["review_status"] = "approved"
        payload["approved_at"] = _iso(now())
        payload["approved_by"] = user_id
        row.status = "approved"
    elif decision == "reject":
        payload["review_status"] = "rejected"
        payload["rejected_at"] = _iso(now())
        row.status = "rejected"
    else:
        payload["review_status"] = "pending_review"
        row.status = "draft"
    payload["review_note"] = body.get("note")
    row.payload = payload
    await db.commit()
    return _view(row)


async def send_pitch_draft(db, user_id, draft_id) -> dict:
    """Never sends. Unapproved -> 403; approved -> ready_to_send_by_user record only."""
    row = await _owned_record(db, user_id, "bgc_pitch_draft", draft_id)
    payload = dict(row.payload or {})
    if payload.get("review_status") != "approved" or row.status != "approved":
        raise AppError(
            "PITCH_AUTO_SEND_DISABLED",
            "Brand pitches are never auto-sent: review, edit and explicitly "
            "approve the draft first",
            403, review_status=payload.get("review_status", "pending_review"),
        )
    payload["review_status"] = "ready_to_send_by_user"
    payload["ready_at"] = _iso(now())
    payload["sent_by_system"] = False
    row.payload = payload
    row.status = "ready_to_send_by_user"
    await db.commit()
    return {
        **_view(row),
        "delivery": "not_sent",
        "message": "Approved pitch is ready; the user must send it themselves. "
                   "Pivot does not send brand outreach.",
    }


FEATURE_PLANS = {
    "brand_pitches": "pro", "brand_deals": "pro", "leads": "pro",
    "invoices": "pro", "revenue": "pro", "marketplace": "pro",
    "advanced_reports": "pro", "daily3": "free", "instagram_analysis": "free",
    "tiktok_analysis": "free",
}


async def gate_upgrade_info(db, feature: str) -> dict:
    key = _norm(feature).replace(" ", "_")
    plan_key = FEATURE_PLANS.get(key)
    plan = None
    if plan_key:
        plan = await db.scalar(
            select(SubscriptionPlan).where(
                SubscriptionPlan.key == plan_key, SubscriptionPlan.status == "active"
            )
        )
    return {
        "feature": key,
        "known_feature": plan_key is not None,
        "required_plan_key": plan_key,
        "required_plan": (
            {"key": plan.key, "name": plan.name, "currency": plan.currency,
             "monthly_price_minor": plan.monthly_price_minor,
             "yearly_price_minor": plan.yearly_price_minor,
             "trial_days": plan.trial_days, "features": plan.features,
             "quotas": plan.quotas}
            if plan else None
        ),
        "plan_configured": plan is not None,
        "pricing_contract": "/public/pricing",
        "upgrade_contract": "/billing/checkout",
        "note": None if plan else "Plan row is not configured yet; pricing is not invented here.",
    }


# ---------------------------------------------------------------- leads v2


async def _get_lead(db, user_id, lead_id) -> BrandLead:
    lead = await db.get(BrandLead, lead_id)
    if lead is None or lead.user_id != user_id:
        raise AppError("NOT_FOUND", "Lead not found", 404)
    return lead


async def create_lead(db, user_id, body: dict) -> dict:
    brand = (body.get("brand") or "").strip()
    if not brand:
        raise AppError("BRAND_REQUIRED", "brand is required", 422)
    contact_key = _norm(body.get("contact_email") or body.get("contact"))
    existing = list(
        (await db.scalars(select(BrandLead).where(BrandLead.user_id == user_id))).all()
    )
    for lead in existing:
        data = lead.data or {}
        if _norm(data.get("brand") or lead.brand_key) == _norm(brand) and contact_key and \
                _norm(data.get("contact_email") or data.get("contact")) == contact_key:
            raise AppError("LEAD_DUPLICATE", "A lead for this brand and contact already exists",
                           409, existing_lead_id=lead.id)
    data = {k: body.get(k) for k in
            ("brand", "contact", "contact_email", "value_minor", "currency", "source", "notes")
            if body.get(k) is not None}
    lead = BrandLead(user_id=user_id, brand_key=_norm(brand),
                     stage=body.get("status") or body.get("stage") or "discovered", data=data)
    db.add(lead)
    await db.flush()
    await db.commit()
    return _lead_view(lead)


async def list_leads(db, user_id, search=None, status=None, limit=50, offset=0) -> dict:
    leads = list(
        (await db.scalars(
            select(BrandLead).where(BrandLead.user_id == user_id)
            .order_by(BrandLead.created_at.desc())
        )).all()
    )
    if status:
        leads = [lead for lead in leads if lead.stage == status]
    if search:
        needle = _norm(search)
        leads = [lead for lead in leads if needle in _norm(
            " ".join(str(v) for v in (lead.data or {}).values()) + " " + lead.brand_key)]
    total = len(leads)
    page = leads[offset:offset + limit]
    return {"items": [_lead_view(lead) for lead in page], "total": total,
            "limit": limit, "offset": offset}


async def get_lead(db, user_id, lead_id) -> dict:
    return _lead_view(await _get_lead(db, user_id, lead_id))


async def patch_lead(db, user_id, lead_id, body: dict) -> dict:
    lead = await _get_lead(db, user_id, lead_id)
    data = dict(lead.data or {})
    for field in ("brand", "contact", "contact_email", "value_minor", "currency", "source", "notes"):
        if body.get(field) is not None:
            data[field] = body[field]
    if body.get("brand"):
        lead.brand_key = _norm(body["brand"])
    if body.get("status") or body.get("stage"):
        lead.stage = body.get("status") or body.get("stage")
    lead.data = data
    await db.commit()
    return _lead_view(lead)


async def delete_lead(db, user_id, lead_id) -> dict:
    lead = await _get_lead(db, user_id, lead_id)
    await db.delete(lead)
    await db.commit()
    return {"id": lead_id, "deleted": True}


async def list_lead_communications(db, user_id, lead_id) -> dict:
    await _get_lead(db, user_id, lead_id)
    rows = [r for r in await _records(db, user_id, "bgc_lead_communication") if r.key == lead_id]
    return {"lead_id": lead_id, "items": [_view(r) for r in rows], "total": len(rows)}


async def add_lead_communication(db, user_id, lead_id, body: dict) -> dict:
    await _get_lead(db, user_id, lead_id)
    if not (body.get("message") or "").strip():
        raise AppError("MESSAGE_REQUIRED", "message is required", 422)
    row = await _add(db, user_id, "bgc_lead_communication", key=lead_id, origin="brand",
                     payload={"lead_id": lead_id, "channel": body.get("channel", "note"),
                              "direction": body.get("direction", "outbound"),
                              "message": body["message"], "sent_by_system": False})
    await db.commit()
    return _view(row)


async def lead_pitch_draft(db, user_id, lead_id, body: dict) -> dict:
    lead = await _get_lead(db, user_id, lead_id)
    data = lead.data or {}
    return await create_pitch_draft(db, user_id, {
        "brand": data.get("brand") or lead.brand_key, "lead_id": lead_id,
        "contact": data.get("contact_email") or data.get("contact"),
        "subject": body.get("subject"), "body": body.get("body"),
    })


# ---------------------------------------------------------------- invoices v2


def _invoice_view(inv: Invoice) -> dict:
    data = inv.data or {}
    return {
        "id": inv.id, "number": inv.number, "lead_id": inv.lead_id,
        "brand": data.get("brand"), "status": inv.status, "currency": inv.currency,
        "total_minor": inv.total_minor, "due_date": _iso(inv.due_date),
        "issued_at": _iso(inv.issued_at), "paid_at": data.get("paid_at"),
        "source": data.get("source", "brand_deal"), "line_items": data.get("line_items", []),
        "created_at": _iso(inv.created_at), "data": data,
    }


async def _user_invoices(db, user_id):
    return list(
        (await db.scalars(
            select(Invoice).where(Invoice.user_id == user_id)
            .order_by(Invoice.created_at.desc())
        )).all()
    )


async def _get_invoice(db, user_id, invoice_id) -> Invoice:
    inv = await db.get(Invoice, invoice_id)
    if inv is None or inv.user_id != user_id:
        raise AppError("NOT_FOUND", "Invoice not found", 404)
    return inv


async def invoice_summary(db, user_id) -> dict:
    invoices = await _user_invoices(db, user_id)
    today = now().date()
    by_currency: dict[str, dict] = {}
    for inv in invoices:
        bucket = by_currency.setdefault(inv.currency, {
            "currency": inv.currency, "count": 0, "total_minor": 0, "paid_minor": 0,
            "outstanding_minor": 0, "overdue_minor": 0, "overdue_count": 0,
            "due_soon_minor": 0, "due_soon_count": 0, "draft_minor": 0,
        })
        bucket["count"] += 1
        bucket["total_minor"] += inv.total_minor
        if inv.status == "paid":
            bucket["paid_minor"] += inv.total_minor
        elif inv.status == "draft":
            bucket["draft_minor"] += inv.total_minor
        elif inv.status not in {"void", "cancelled"}:
            bucket["outstanding_minor"] += inv.total_minor
            if inv.due_date < today:
                bucket["overdue_minor"] += inv.total_minor
                bucket["overdue_count"] += 1
            elif inv.due_date <= today + timedelta(days=7):
                bucket["due_soon_minor"] += inv.total_minor
                bucket["due_soon_count"] += 1
    return {"by_currency": list(by_currency.values()),
            "total_invoices": len(invoices),
            "evidence": "aggregated_from_records" if invoices else "no_records_yet"}


async def list_invoices(db, user_id, status=None, brand=None, date_from=None,
                        date_to=None, limit=50, offset=0) -> dict:
    invoices = await _user_invoices(db, user_id)
    if status:
        invoices = [i for i in invoices if i.status == status]
    if brand:
        invoices = [i for i in invoices if _norm((i.data or {}).get("brand")) == _norm(brand)]
    if date_from:
        invoices = [i for i in invoices if i.due_date >= date_from]
    if date_to:
        invoices = [i for i in invoices if i.due_date <= date_to]
    total = len(invoices)
    return {"items": [_invoice_view(i) for i in invoices[offset:offset + limit]],
            "total": total, "limit": limit, "offset": offset}


async def create_invoice(db, user_id, body: dict) -> dict:
    if body.get("total_minor") is None and not body.get("line_items"):
        raise AppError("TOTAL_REQUIRED", "total_minor or line_items is required", 422)
    total = body.get("total_minor")
    if total is None:
        total = sum(int(item.get("amount_minor", 0)) for item in body["line_items"])
    max_number = await db.scalar(
        select(func.max(Invoice.number)).where(Invoice.user_id == user_id)
    )
    status = body.get("status") or "draft"
    inv = Invoice(
        user_id=user_id, lead_id=body.get("lead_id"), number=(max_number or 1000) + 1,
        currency=(body.get("currency") or "GBP").upper(), status=status,
        total_minor=int(total),
        due_date=body.get("due_date") or (now().date() + timedelta(days=14)),
        issued_at=now() if status not in {"draft"} else None,
        data={"brand": body.get("brand"), "source": body.get("source", "brand_deal"),
              "line_items": body.get("line_items", []), "notes": body.get("notes"),
              "paid_at": _iso(now()) if status == "paid" else None},
    )
    db.add(inv)
    await db.flush()
    await db.commit()
    return _invoice_view(inv)


async def patch_invoice(db, user_id, invoice_id, body: dict) -> dict:
    inv = await _get_invoice(db, user_id, invoice_id)
    new_status = body.get("status")
    editable_fields = {"total_minor", "currency", "due_date", "brand", "line_items", "notes"}
    if inv.status != "draft" and editable_fields & set(body):
        raise AppError("INVOICE_ISSUED_LOCKED",
                       "Issued invoices cannot be edited; void and reissue instead", 409)
    if inv.status == "draft":
        if body.get("total_minor") is not None:
            inv.total_minor = int(body["total_minor"])
        if body.get("currency"):
            inv.currency = body["currency"].upper()
        if body.get("due_date"):
            inv.due_date = body["due_date"]
        data = dict(inv.data or {})
        for field in ("brand", "line_items", "notes", "source"):
            if body.get(field) is not None:
                data[field] = body[field]
        inv.data = data
    if new_status and new_status != inv.status:
        inv.status = new_status
        if new_status not in {"draft"} and inv.issued_at is None:
            inv.issued_at = now()
        if new_status == "paid":
            data = dict(inv.data or {})
            data["paid_at"] = _iso(now())
            inv.data = data
    await db.commit()
    return _invoice_view(inv)


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def invoice_pdf_bytes(inv: Invoice) -> bytes:
    """Minimal valid single-page PDF (reportlab is not installed in this repo)."""
    view = _invoice_view(inv)
    lines = [
        f"Invoice #{view['number']}", f"Brand: {view['brand'] or '-'}",
        f"Status: {view['status']}", f"Currency: {view['currency']}",
        f"Total (minor units): {view['total_minor']}",
        f"Due date: {view['due_date']}", f"Issued: {view['issued_at'] or '-'}",
    ]
    for item in view["line_items"] or []:
        if isinstance(item, dict):
            lines.append(f"- {item.get('description', 'item')}: {item.get('amount_minor', 0)}")
    content = "BT /F1 14 Tf 56 780 Td " + " ".join(
        f"({_pdf_escape(str(line))}) Tj 0 -22 Td" for line in lines
    ) + " ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
              f"startxref\n{xref}\n%%EOF".encode())
    return out.getvalue()


async def invoice_pdf(db, user_id, invoice_id) -> bytes:
    return invoice_pdf_bytes(await _get_invoice(db, user_id, invoice_id))


async def remind_invoice(db, user_id, invoice_id) -> dict:
    inv = await _get_invoice(db, user_id, invoice_id)
    row = await _add(db, user_id, "bgc_notification", key=invoice_id, status="unread",
                     payload={"type": "invoice_reminder", "invoice_id": invoice_id,
                              "invoice_number": inv.number,
                              "title": f"Invoice #{inv.number} reminder",
                              "email_delivery": "not_configured" if not _smtp_configured()
                              else "not_sent_no_recipient_on_record"})
    await db.commit()
    return {**_view(row), "email_sent": False,
            "note": "Reminder recorded in inbox; no email is sent without a "
                    "configured SMTP account and a recipient on record."}


# ---------------------------------------------------------------- revenue


def _paid_at(inv: Invoice) -> datetime:
    raw = (inv.data or {}).get("paid_at")
    if raw:
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return inv.issued_at or inv.created_at


async def _paid_invoices(db, user_id, date_from=None, date_to=None):
    invoices = [i for i in await _user_invoices(db, user_id) if i.status == "paid"]
    if date_from:
        invoices = [i for i in invoices if _paid_at(i).date() >= date_from]
    if date_to:
        invoices = [i for i in invoices if _paid_at(i).date() <= date_to]
    return invoices


async def revenue(db, user_id, date_from=None, date_to=None) -> dict:
    invoices = await _paid_invoices(db, user_id, date_from, date_to)
    by_period: dict[tuple, int] = defaultdict(int)
    by_source: dict[tuple, int] = defaultdict(int)
    by_currency: dict[str, int] = defaultdict(int)
    for inv in invoices:
        period = _paid_at(inv).strftime("%Y-%m")
        source = (inv.data or {}).get("source", "brand_deal")
        by_period[(period, inv.currency)] += inv.total_minor
        by_source[(source, inv.currency)] += inv.total_minor
        by_currency[inv.currency] += inv.total_minor
    return {
        "from": _iso(date_from), "to": _iso(date_to),
        "paid_invoice_count": len(invoices),
        "totals_by_currency_minor": dict(by_currency),
        "by_period": [{"period": p, "currency": c, "total_minor": v}
                      for (p, c), v in sorted(by_period.items())],
        "by_source": [{"source": s, "currency": c, "total_minor": v}
                      for (s, c), v in sorted(by_source.items())],
        "invoices": [_invoice_view(i) for i in invoices],
        "evidence": "paid_invoice_records" if invoices else "no_paid_invoices_yet",
    }


async def revenue_forecast(db, user_id, currency: str = "GBP") -> dict:
    currency = currency.upper()
    invoices = [i for i in await _paid_invoices(db, user_id) if i.currency == currency]
    monthly: dict[str, int] = defaultdict(int)
    for inv in invoices:
        monthly[_paid_at(inv).strftime("%Y-%m")] += inv.total_minor
    series = [{"period": p, "total_minor": monthly[p]} for p in sorted(monthly)]
    if len(series) < 3:
        return {"status": "unavailable", "currency": currency, "series": series,
                "forecast": [], "confidence": None,
                "reason": "At least 3 months of paid-invoice history are required; "
                          f"only {len(series)} month(s) on record. No forecast is invented."}
    values = [point["total_minor"] for point in series]
    n = len(values)
    mean_x, mean_y = (n - 1) / 2, sum(values) / n
    denom = sum((x - mean_x) ** 2 for x in range(n)) or 1
    slope = sum((x - mean_x) * (y - mean_y) for x, y in enumerate(values)) / denom
    intercept = mean_y - slope * mean_x
    last = datetime.strptime(series[-1]["period"], "%Y-%m")
    forecast = []
    for step in range(1, 4):
        month = last.month + step
        year = last.year + (month - 1) // 12
        month = (month - 1) % 12 + 1
        forecast.append({"period": f"{year:04d}-{month:02d}",
                         "forecast_minor": max(0, round(intercept + slope * (n - 1 + step)))})
    variance = sum((y - mean_y) ** 2 for y in values) / n
    confidence = round(max(0.1, min(0.9, 0.4 + 0.08 * n - (0.2 if variance > mean_y ** 2 else 0))), 2)
    return {"status": "ok", "currency": currency, "series": series, "forecast": forecast,
            "confidence": confidence, "method": "linear_trend_on_paid_invoices",
            "label": "estimate_not_guarantee"}


async def revenue_csv(db, user_id, date_from=None, date_to=None) -> str:
    invoices = await _paid_invoices(db, user_id, date_from, date_to)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["invoice_id", "number", "brand", "source", "currency",
                     "total_minor", "paid_at", "due_date"])
    for inv in invoices:
        view = _invoice_view(inv)
        writer.writerow([inv.id, inv.number, view["brand"] or "", view["source"],
                         inv.currency, inv.total_minor, _iso(_paid_at(inv)), view["due_date"]])
    return buffer.getvalue()


# ---------------------------------------------------------------- notifications

DEFAULT_PREFS = {"email": True, "in_app": True, "weekly_report": True,
                 "invoice_reminders": True, "brand_updates": True}


async def get_notification_prefs(db, user_id) -> dict:
    rows = await _records(db, user_id, "bgc_notification_prefs")
    prefs = dict(DEFAULT_PREFS)
    if rows:
        prefs.update(rows[0].payload or {})
    return {"preferences": prefs, "email_delivery_configured": _smtp_configured()}


async def put_notification_prefs(db, user_id, body: dict) -> dict:
    rows = await _records(db, user_id, "bgc_notification_prefs")
    prefs = dict(DEFAULT_PREFS)
    if rows:
        prefs.update(rows[0].payload or {})
    for key in DEFAULT_PREFS:
        if body.get(key) is not None:
            prefs[key] = bool(body[key])
    if rows:
        rows[0].payload = prefs
    else:
        await _add(db, user_id, "bgc_notification_prefs", key="prefs", payload=prefs)
    await db.commit()
    return {"preferences": prefs, "email_delivery_configured": _smtp_configured()}


async def notification_inbox(db, user_id, unread_only=False) -> dict:
    rows = await _records(db, user_id, "bgc_notification")
    if unread_only:
        rows = [r for r in rows if r.status == "unread"]
    return {"items": [_view(r) for r in rows], "total": len(rows),
            "unread": sum(1 for r in rows if r.status == "unread")}


async def mark_notification_read(db, user_id, notification_id) -> dict:
    row = await _owned_record(db, user_id, "bgc_notification", notification_id)
    row.status = "read"
    payload = dict(row.payload or {})
    payload["read_at"] = _iso(now())
    row.payload = payload
    await db.commit()
    return _view(row)


async def test_notification(db, user_id) -> dict:
    row = await _add(db, user_id, "bgc_notification", key="test", status="unread",
                     payload={"type": "test", "title": "Test notification",
                              "message": "In-app notifications are working.",
                              "email_sent": False})
    await db.commit()
    return {**_view(row), "delivery": "inbox_only"}


# ---------------------------------------------------------------- password reset


async def request_password_reset(db, email: str) -> dict:
    """Same response whether or not the account exists; token never returned."""
    user = await db.scalar(select(User).where(func.lower(User.email) == _norm(email)))
    if user is not None:
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        await _add(db, user.id, "bgc_password_reset", key=token_hash, status="pending",
                   origin="system",
                   payload={"expires_at": _iso(now() + timedelta(hours=1)), "used": False})
        await db.commit()
        if _smtp_configured() and user.email:
            try:
                _send_email(user.email, "Reset your Pivot password",
                            f"Use this token within 1 hour to reset your password:\n\n{token}\n")
            except Exception:  # delivery failure must not leak account existence
                pass
    return {
        "status": "accepted",
        "message": "If an account exists for that email, reset instructions will be sent.",
        "delivery": "accepted_if_account_exists" if _smtp_configured() else "not_configured",
    }


async def confirm_password_reset(db, token: str, new_password: str) -> dict:
    if len(new_password or "") < 8:
        raise AppError("PASSWORD_TOO_SHORT", "Password must be at least 8 characters", 422)
    token_hash = hashlib.sha256((token or "").encode()).hexdigest()
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.kind == "bgc_password_reset", CompletionRecord.key == token_hash
        )
    )
    if row is None or row.status != "pending":
        raise AppError("RESET_TOKEN_INVALID", "Reset token is invalid or already used", 400)
    expires = (row.payload or {}).get("expires_at")
    if expires and datetime.fromisoformat(expires) < now():
        row.status = "expired"
        await db.commit()
        raise AppError("RESET_TOKEN_EXPIRED", "Reset token has expired", 400)
    user = await db.get(User, row.user_id)
    if user is None:
        raise AppError("RESET_TOKEN_INVALID", "Reset token is invalid or already used", 400)
    user.password_hash = passwords.hash(new_password)
    payload = dict(row.payload or {})
    payload["used"] = True
    payload["used_at"] = _iso(now())
    row.payload = payload
    row.status = "used"
    await db.commit()
    return {"status": "password_updated", "user_id": user.id}


# ---------------------------------------------------------------- legal

LEGAL_DOCUMENTS = {
    "terms": {
        "slug": "terms", "title": "Terms of Service", "version": "2026-12-23.1",
        "effective_date": "2026-12-23",
        "content": "Pivot provides creator analytics and planning tools. Brand "
                   "outreach is never sent automatically; the user reviews, edits "
                   "and sends pitches themselves. Marketplace and payout features "
                   "remain gated until separately enabled.",
    },
    "privacy": {
        "slug": "privacy", "title": "Privacy Policy", "version": "2026-12-23.1",
        "effective_date": "2026-12-23",
        "content": "Pivot stores creator-owned account data, analysis records and "
                   "commercial records the user creates. Raw media and comments are "
                   "retention-limited; user work is preserved until deletion is "
                   "requested and confirmed.",
    },
}


def legal_documents() -> dict:
    return {"documents": [
        {k: doc[k] for k in ("slug", "title", "version", "effective_date")}
        for doc in LEGAL_DOCUMENTS.values()
    ]}


def legal_document(slug: str) -> dict:
    doc = LEGAL_DOCUMENTS.get(_norm(slug))
    if doc is None:
        raise AppError("NOT_FOUND", "Legal document not found", 404)
    return dict(doc)


async def record_consent(db, user_id, body: dict) -> dict:
    doc = legal_document(body.get("slug") or "")
    if body.get("version") and body["version"] != doc["version"]:
        raise AppError("CONSENT_VERSION_MISMATCH",
                       "Consent must reference the current document version", 409,
                       current_version=doc["version"])
    row = await _add(db, user_id, "bgc_legal_consent", key=doc["slug"], origin="system",
                     payload={"slug": doc["slug"], "version": doc["version"],
                              "accepted": bool(body.get("accepted", True)),
                              "accepted_at": _iso(now())})
    await db.commit()
    return _view(row)


async def data_deletion_status(db, user_id) -> dict:
    rows = await _records(db, user_id, "bgc_data_deletion")
    if not rows:
        return {"status": "no_request", "requested_at": None, "completed_at": None}
    latest = rows[0]
    return {"status": latest.status, **(latest.payload or {}), "id": latest.id}


# ---------------------------------------------------------------- public


def landing_contract() -> dict:
    return {
        "claims": [
            {"feature": "instagram_analysis", "label": "Instagram analysis",
             "availability": "available", "gated": False},
            {"feature": "tiktok_analysis", "label": "TikTok analysis (Release 1)",
             "availability": "release_1", "gated": True,
             "note": "TikTok is a Release 1 requirement, not a placeholder; "
                     "availability follows the platform registry."},
            {"feature": "daily3", "label": "Daily 3 content ideas",
             "availability": "available", "gated": False},
            {"feature": "brand_deals", "label": "Brand deals workspace",
             "availability": "gated", "gated": True,
             "note": "Pitches are review-first and never auto-sent."},
            {"feature": "marketplace", "label": "Creator marketplace",
             "availability": "coming_soon", "gated": True},
            {"feature": "youtube_analysis", "label": "YouTube analysis",
             "availability": "coming_soon", "gated": True},
        ],
        "pricing_contract": "/public/pricing",
        "waitlist_contract": "/public/waitlist",
        "honesty_rule": "Gated or coming-soon features are labelled, never sold as live.",
    }


async def pricing_contract(db) -> dict:
    plans = list(
        (await db.scalars(
            select(SubscriptionPlan).where(SubscriptionPlan.status == "active")
            .order_by(SubscriptionPlan.sort_order)
        )).all()
    )
    return {
        "status": "ok" if plans else "no_plans_configured",
        "plans": [
            {"key": p.key, "name": p.name, "description": p.description,
             "currency": p.currency, "monthly_price_minor": p.monthly_price_minor,
             "yearly_price_minor": p.yearly_price_minor, "trial_days": p.trial_days,
             "features": p.features, "limits": p.quotas, "version": p.version}
            for p in plans
        ],
        "note": None if plans else "No active billing plans are configured yet; "
                                   "prices are not invented in this contract.",
    }


async def join_waitlist(db, body: dict) -> dict:
    email = _norm(body.get("email"))
    if "@" not in email:
        raise AppError("EMAIL_INVALID", "A valid email is required", 422)
    existing = [r for r in await _admin_records(db, "bgc_waitlist") if r.key == email]
    if existing:
        return {"status": "already_on_waitlist", "email": email}
    row = await _add_admin(db, "bgc_waitlist", key=email,
                           payload={"email": email, "source": body.get("source", "landing"),
                                    "interest": body.get("interest")})
    await db.commit()
    return {"status": "joined", "id": row.id, "email": email}


# ---------------------------------------------------------------- admin contracts

SLA_TARGETS = [
    {"metric": "sync_freshness_minutes", "target": 15, "comparator": "<="},
    {"metric": "analysis_p95_minutes", "target": 5, "comparator": "<", "percentile": 95},
    {"metric": "daily3_p95_minutes", "target": 3, "comparator": "<", "percentile": 95},
]


async def sla_report(db) -> dict:
    measured_rows = await _admin_records(db, "bgc_sla_measurement")
    measured: dict[str, list] = defaultdict(list)
    for row in measured_rows:
        payload = row.payload or {}
        if payload.get("metric") and payload.get("value") is not None:
            measured[payload["metric"]].append(float(payload["value"]))
    metrics = []
    for target in SLA_TARGETS:
        values = measured.get(target["metric"], [])
        if values:
            ordered = sorted(values)
            p95 = ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]
            metrics.append({**target, "status": "measured", "samples": len(values),
                            "p95": p95, "mean": round(sum(values) / len(values), 3),
                            "met": p95 <= target["target"]})
        else:
            metrics.append({**target, "status": "no_data", "samples": 0, "p95": None,
                            "mean": None, "met": None})
    return {"targets": SLA_TARGETS, "metrics": metrics,
            "evidence": "measured_records" if measured_rows else "no_data"}


async def failed_jobs(db) -> dict:
    rows = await _admin_records(db, "bgc_failed_job")
    return {"items": [_view(r) for r in rows], "total": len(rows),
            "evidence": "records" if rows else "no_failed_jobs_recorded"}


async def manual_retry(db, job_id: str, actor: str) -> dict:
    rows = [r for r in await _admin_records(db, "bgc_failed_job")
            if r.id == job_id or r.key == job_id]
    if not rows:
        raise AppError("NOT_FOUND", "Failed job not found", 404)
    job = rows[0]
    payload = dict(job.payload or {})
    payload["retry_requested_at"] = _iso(now())
    payload["retry_requested_by"] = actor
    payload["retry_count"] = int(payload.get("retry_count", 0)) + 1
    job.payload = payload
    job.status = "retry_requested"
    await db.commit()
    return {**_view(job), "note": "Retry recorded; worker pickup is asynchronous."}


async def cost_report(db) -> dict:
    rows = await _admin_records(db, "bgc_cost_measurement")
    measured = [_view(r) for r in rows]
    return {
        "status": "measured" if rows else "estimate_only",
        "label": "measured" if rows else "honest_estimate_no_measured_costs_yet",
        "approach_a": {"name": "per_analysis_llm_cost",
                       "fields": ["input_tokens", "output_tokens", "model", "cost_minor"],
                       "measured_total_minor": sum(
                           int((r.payload or {}).get("cost_minor", 0)) for r in rows
                           if (r.payload or {}).get("approach") == "a") or None},
        "approach_b": {"name": "per_creator_monthly_blended_cost",
                       "fields": ["active_creators", "total_cost_minor", "cost_per_creator_minor"],
                       "measured_total_minor": sum(
                           int((r.payload or {}).get("cost_minor", 0)) for r in rows
                           if (r.payload or {}).get("approach") == "b") or None},
        "measurements": measured,
    }


async def acceptance_results(db) -> dict:
    rows = await _admin_records(db, "bgc_acceptance_result")
    counts = Counter(r.status for r in rows)
    return {"items": [_view(r) for r in rows], "total": len(rows),
            "by_status": dict(counts),
            "evidence": "records" if rows else "no_acceptance_results_recorded"}


def session_contract() -> dict:
    return {
        "auth": "bearer_access_token",
        "admin_auth": "X-Admin-Key header or admin-role bearer token",
        "access_token_ttl_seconds": 3600,
        "refresh": "rotating_refresh_token",
        "password_reset": "/auth/password-reset/request",
        "note": "Contract fields only; token values are never returned here.",
    }


async def leader_corpus_target(db) -> dict:
    leaders = list(
        (await db.scalars(
            select(LeaderProfile).where(LeaderProfile.status == "approved")
        )).all()
    )
    counts: Counter = Counter()
    for leader in leaders:
        for area in leader.content_areas or []:
            counts[str(area)] += 1
        for taxonomy_id in leader.taxonomy_ids or []:
            counts[str(taxonomy_id)] += 1
    subcategories = [
        {"subcategory": name, "approved_leaders": count,
         "target_min": 10, "target_max": 15,
         "status": "met" if 10 <= count <= 15 else ("below_target" if count < 10 else "above_target")}
        for name, count in sorted(counts.items())
    ]
    return {"target_per_subcategory": {"min": 10, "max": 15},
            "subcategories": subcategories,
            "evidence": "approved_leader_records" if leaders else "no_approved_leaders_yet"}


# ---------------------------------------------------------------- reports


async def list_reports(db, user_id) -> dict:
    rows = await _records(db, user_id, "bgc_report")
    return {"items": [_view(r) for r in rows], "total": len(rows),
            "evidence": "records" if rows else "no_reports_yet"}


async def get_report(db, user_id, report_id) -> dict:
    return _view(await _owned_record(db, user_id, "bgc_report", report_id))


async def generate_weekly_report(db, user_id) -> dict:
    since = now() - timedelta(days=7)
    leads = list((await db.scalars(select(BrandLead).where(BrandLead.user_id == user_id))).all())
    invoices = await _user_invoices(db, user_id)
    notifications = await _records(db, user_id, "bgc_notification")
    summary = {
        "period_start": _iso(since), "period_end": _iso(now()),
        "leads_total": len(leads),
        "leads_by_stage": dict(Counter(lead.stage for lead in leads)),
        "invoices_total": len(invoices),
        "paid_minor_by_currency": dict(Counter(
            {c: sum(i.total_minor for i in invoices if i.currency == c and i.status == "paid")
             for c in {i.currency for i in invoices}})),
        "notifications_unread": sum(1 for r in notifications if r.status == "unread"),
    }
    empty = not leads and not invoices and not notifications
    row = await _add(db, user_id, "bgc_report", key="weekly", status="generated",
                     payload={"type": "weekly", "summary": summary,
                              "evidence": "honest_empty" if empty else "aggregated_from_records"})
    await db.commit()
    return _view(row)


async def learning_loop_report(db, user_id) -> dict:
    rows = await _records(db, user_id, "bgc_learning_loop")
    stages = {"recommendation": [], "published": [], "performance": [], "learned": []}
    for row in rows:
        stage = (row.payload or {}).get("stage") or row.status
        if stage in stages:
            stages[stage].append(_view(row))
    return {"stages": stages,
            "counts": {stage: len(items) for stage, items in stages.items()},
            "evidence": "records" if rows else "no_learning_loop_records_yet"}


async def confidence_progression(db, user_id) -> dict:
    rows = await _records(db, user_id, "bgc_confidence")
    points = sorted(
        ({"at": (r.payload or {}).get("at") or _iso(r.created_at),
          "confidence": (r.payload or {}).get("confidence"),
          "subject": (r.payload or {}).get("subject")} for r in rows),
        key=lambda point: str(point["at"]),
    )
    return {"points": points,
            "evidence": "records" if points else "no_confidence_records_yet"}


# ---------------------------------------------------------------- marketplace preserve


def marketplace_creator_contract() -> dict:
    return {
        "role": "creator",
        "review_requests": "/marketplace/review-requests",
        "disputes": "/marketplace/disputes",
        "status": "/marketplace/status-v2",
        "payouts": "env_gated",
        "note": "Marketplace is preserved, not launched; payout claims stay gated "
                "until Stripe Connect is configured.",
    }


async def marketplace_review_request(db, user_id, body: dict) -> dict:
    row = await _add(db, user_id, "bgc_marketplace_review_request", status="pending",
                     origin="brand",
                     payload={"brand": body.get("brand"), "campaign_ref": body.get("campaign_ref"),
                              "message": body.get("message")})
    await db.commit()
    return _view(row)


async def marketplace_dispute(db, user_id, body: dict) -> dict:
    if not (body.get("reason") or "").strip():
        raise AppError("REASON_REQUIRED", "Dispute reason is required", 422)
    row = await _add(db, user_id, "bgc_marketplace_dispute", status="open", origin="brand",
                     payload={"reason": body["reason"], "campaign_ref": body.get("campaign_ref"),
                              "amount_minor": body.get("amount_minor"),
                              "currency": (body.get("currency") or "GBP").upper()})
    await db.commit()
    return _view(row)


def marketplace_status() -> dict:
    connect_configured = bool(os.environ.get("STRIPE_CONNECT_CLIENT_ID"))
    return {
        "status": "gated",
        "payouts_enabled": connect_configured,
        "payout_delivery": "stripe_connect_configured" if connect_configured else "not_configured",
        "note": "No payout is promised while Stripe Connect is unconfigured.",
    }


# ---------------------------------------------------------------- settings extras


def platform_registry() -> dict:
    return {
        "platforms": [
            {"key": "instagram", "release": "R1", "status": "available"},
            {"key": "tiktok", "release": "R1", "status": "release_1_required",
             "note": "TikTok is mandatory in Release 1, never a placeholder."},
            {"key": "youtube", "release": "R2", "status": "coming_soon"},
            {"key": "linkedin", "release": "R2", "status": "coming_soon"},
            {"key": "x", "release": "R2", "status": "coming_soon"},
        ],
        "single_source_of_truth": True,
    }


async def niche_correction(db, user_id, body: dict) -> dict:
    corrected = (body.get("corrected_niche") or "").strip()
    if not corrected:
        raise AppError("NICHE_REQUIRED", "corrected_niche is required", 422)
    row = await _add(db, user_id, "bgc_niche_correction", key=_norm(corrected),
                     payload={"previous_niche": body.get("previous_niche"),
                              "corrected_niche": corrected, "reason": body.get("reason")})
    await db.commit()
    return {**_view(row),
            "effect_rule": "Corrected niche overrides inferred niche for future "
                           "recommendations; historical analysis is not rewritten."}


async def deletion_receipt(db, user_id) -> dict:
    status = await data_deletion_status(db, user_id)
    return {"receipt": status,
            "retention": {"raw_media_days": 30, "comments_days": 90,
                          "user_work": "preserved_until_deletion_confirmed"}}
