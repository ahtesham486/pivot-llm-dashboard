from sqlalchemy import func, select

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import BrandLead, Campaign, EngineEvent, Invoice, PaymentEvent
from app.models.entities import User, now, uid


class CommercialService:
    def __init__(self, db, user_id):
        self.db, self.user_id = db, user_id

    async def pitch(self, lead_id, instruction, run_id):
        from app.models.engine import CreatorProfile
        from app.models.entities import InstagramAccount
        from app.schemas.commercial import PitchDraft
        from app.services.engine_policy import validate_references
        from app.services.entitlements import require_feature
        from app.services.llm import LLMClient

        await require_feature(self.db, self.user_id, "brand_outreach")
        lead = await owned(self.db, BrandLead, lead_id, self.user_id)
        previous = next(
            (r for r in lead.data.get("outreach", []) if r.get("generation_job_id") == run_id), None
        )
        if previous:
            return previous
        account = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.user_id)
        )
        creator = await self.db.scalar(
            select(CreatorProfile).where(CreatorProfile.user_id == self.user_id)
        )
        evidence = [
            {
                "id": lead.id,
                "brand_name": lead.data["brand_name"],
                "opportunity_type": lead.data["opportunity_type"],
                "metrics": {},
                "source": "creator_recorded_opportunity",
            }
        ]
        if account:
            evidence.append(
                {
                    "id": account.id,
                    "metrics": {"followers": account.profile.get("followers_count")},
                    "source": "connected_account_profile",
                }
            )
        draft = await LLMClient(self.db, self.user_id, run_id).generate(
            "brand_pitch",
            {
                "instruction": instruction,
                "evidence": evidence,
                "creator": {
                    k: creator.data.get(k)
                    for k in ["creator_name", "content_areas", "country", "tone"]
                }
                if creator
                else {},
            },
            PitchDraft,
        )
        data = draft.model_dump(mode="json")
        validate_references(
            {"rationale": data["message"] + " " + data["rationale"], "evidence": data["evidence"]},
            evidence,
        )
        event = {
            "id": uid(),
            "kind": "pitch_draft",
            "generation_job_id": run_id,
            "draft": data,
            "automatically_sent": False,
            "send_requires_creator_approval": True,
        }
        lead.data = {**lead.data, "outreach": [*lead.data.get("outreach", []), event]}
        return event

    async def create_lead(self, body):
        key = " ".join(body.brand_name.casefold().split())
        existing = (
            await self.db.scalars(
                select(BrandLead).where(
                    BrandLead.user_id == self.user_id, BrandLead.brand_key == key
                )
            )
        ).all()
        if existing and not body.previous_approach_acknowledged:
            raise AppError(
                "PREVIOUS_BRAND_APPROACH",
                "Review previous approaches before adding another opportunity",
                409,
                lead_ids=[r.id for r in existing],
            )
        row = BrandLead(
            user_id=self.user_id,
            brand_key=key,
            stage="lead",
            data={
                **body.model_dump(mode="json"),
                "source": "creator_added",
                "agreed_minor": None,
                "outreach": [],
                "history": [],
            },
        )
        self.db.add(row)
        await self.db.flush()
        return row

    async def change_stage(self, lead_id, body):
        row = await owned(self.db, BrandLead, lead_id, self.user_id)
        if body.stage in {"contacted", "agreed", "delivered", "completed"} and not body.confirmed:
            raise AppError(
                "CONFIRMATION_REQUIRED", "Confirm this real-world action; it is never inferred", 422
            )
        data = dict(row.data)
        if body.agreed_minor is not None:
            if body.stage != "agreed" or not body.confirmed:
                raise AppError(
                    "AGREEMENT_REQUIRED", "Record agreed value only with confirmed agreement", 422
                )
            data["agreed_minor"] = body.agreed_minor
        data["history"] = [
            *data.get("history", []),
            {
                "from": row.stage,
                "to": body.stage,
                "note": body.note,
                "confirmed_by_creator": body.confirmed,
                "at": now().isoformat(),
            },
        ]
        row.stage, row.data = body.stage, data
        return row

    async def communication(self, lead_id, body):
        row = await owned(self.db, BrandLead, lead_id, self.user_id)
        if body.occurred_on > now().date() and body.kind in {"sent", "response"}:
            raise AppError(
                "FUTURE_COMMUNICATION",
                "A future task is not a sent message or received response",
                422,
            )
        event = {
            "id": uid(),
            **body.model_dump(mode="json"),
            "provenance": "creator_recorded",
            "automatically_sent": False,
        }
        row.data = {**row.data, "outreach": [*row.data.get("outreach", []), event]}
        return event

    async def campaign(self, lead_id, body):
        lead = await owned(self.db, BrandLead, lead_id, self.user_id)
        if lead.stage not in {"agreed", "campaign", "delivered", "completed"}:
            raise AppError(
                "DEAL_NOT_AGREED", "Confirm the agreement before planning campaign obligations", 409
            )
        row = Campaign(
            user_id=self.user_id,
            lead_id=lead.id,
            status="planned",
            data=body.model_dump(mode="json"),
        )
        self.db.add(row)
        await self.db.flush()
        return row

    async def create_invoice(self, body):
        await self.db.scalar(select(User).where(User.id == self.user_id).with_for_update())
        if body.lead_id:
            lead = await owned(self.db, BrandLead, body.lead_id, self.user_id)
            if lead.stage not in {"agreed", "campaign", "delivered", "completed"}:
                raise AppError(
                    "DEAL_NOT_AGREED", "Create deal invoices only for confirmed agreements", 409
                )
        number = (
            await self.db.scalar(
                select(func.max(Invoice.number)).where(Invoice.user_id == self.user_id)
            )
            or 0
        ) + 1
        total = (
            sum(i.quantity * i.unit_minor for i in body.items)
            + body.tax_minor
            - body.discount_minor
        )
        row = Invoice(
            user_id=self.user_id,
            lead_id=body.lead_id,
            number=number,
            currency=body.currency,
            status="draft",
            total_minor=total,
            due_date=body.due_date,
            data={
                **body.model_dump(mode="json"),
                "tax_provenance": "creator_entered",
                "issued_snapshot": None,
            },
        )
        self.db.add(row)
        await self.db.flush()
        return await self.view_invoice(row)

    async def amounts(self, invoice):
        events = (
            await self.db.scalars(
                select(PaymentEvent).where(
                    PaymentEvent.invoice_id == invoice.id, PaymentEvent.user_id == self.user_id
                )
            )
        ).all()
        paid = sum(e.amount_minor for e in events if e.kind == "payment")
        refunded = sum(e.amount_minor for e in events if e.kind == "refund")
        credits = sum(e.amount_minor for e in events if e.kind == "credit_note")
        received = paid - refunded
        return {
            "invoiced_minor": invoice.total_minor,
            "credited_minor": credits,
            "received_minor": received,
            "refunded_minor": refunded,
            "balance_minor": max(0, invoice.total_minor - credits - received),
        }

    async def view_invoice(self, row):
        amounts = await self.amounts(row)
        status = row.status
        if status not in {"draft", "cancelled", "written_off"}:
            if amounts["balance_minor"] == 0:
                status = (
                    "paid" if amounts["received_minor"] > 0 or row.total_minor == 0 else "cancelled"
                )
            elif row.due_date < now().date():
                status = "overdue"
            elif amounts["received_minor"] > 0:
                status = "part_paid"
            else:
                status = "sent"
        return {
            "id": row.id,
            "number": row.number,
            "currency": row.currency,
            "status": status,
            "due_date": str(row.due_date),
            "issued_at": row.issued_at.isoformat() if row.issued_at else None,
            "data": row.data,
            **amounts,
        }

    async def invoice_action(self, invoice_id, body, request_key):
        row = await owned(self.db, Invoice, invoice_id, self.user_id)
        await self.db.refresh(row, with_for_update=True)
        current = await self.view_invoice(row)
        if body.action == "issue":
            if row.status != "draft":
                raise AppError(
                    "INVOICE_LOCKED", "Invoice already issued; fields are immutable", 409
                )
            row.status, row.issued_at = "sent", now()
            row.data = {
                **row.data,
                "issued_snapshot": {
                    "number": row.number,
                    "total_minor": row.total_minor,
                    "currency": row.currency,
                    "due_date": str(row.due_date),
                    "items": row.data["items"],
                    "issued_at": row.issued_at.isoformat(),
                },
            }
        elif body.action == "cancel":
            if current["received_minor"] != 0 or row.status in {"cancelled", "written_off"}:
                raise AppError("CANNOT_CANCEL", "Only unpaid invoices may be cancelled", 409)
            row.status = "cancelled"
        elif body.action == "write_off":
            if current["balance_minor"] <= 0 or row.status in {"draft", "cancelled", "written_off"}:
                raise AppError(
                    "CANNOT_WRITE_OFF", "Only issued outstanding balances may be written off", 409
                )
            row.status = "written_off"
        else:
            if row.status in {"draft", "cancelled", "written_off"}:
                raise AppError(
                    "INVOICE_STATE", "This invoice cannot receive a financial event", 409
                )
            amount = body.amount_minor
            if not amount:
                raise AppError("AMOUNT_REQUIRED", "Specify positive minor-unit amount", 422)
            if body.action == "payment" and amount > current["balance_minor"]:
                raise AppError("OVERPAYMENT", "Payment exceeds outstanding balance", 422)
            if (
                body.action == "credit_note"
                and amount > row.total_minor - current["credited_minor"]
            ):
                raise AppError("EXCESS_CREDIT", "Credits exceed original invoice amount", 422)
            if body.action == "refund":
                original = await owned(
                    self.db, PaymentEvent, body.original_payment_id or "", self.user_id
                )
                if original.invoice_id != row.id or original.kind != "payment":
                    raise AppError(
                        "INVALID_REFUND",
                        "Refund must reference an original payment on this invoice",
                        422,
                    )
                refunds = (
                    await self.db.scalars(
                        select(PaymentEvent).where(
                            PaymentEvent.invoice_id == row.id, PaymentEvent.kind == "refund"
                        )
                    )
                ).all()
                prior = sum(
                    e.amount_minor
                    for e in refunds
                    if e.data.get("original_payment_id") == original.id
                )
                if amount > original.amount_minor - prior:
                    raise AppError(
                        "EXCESS_REFUND", "Refund exceeds remaining original payment", 422
                    )
            event = PaymentEvent(
                user_id=self.user_id,
                invoice_id=row.id,
                event_key=request_key,
                kind=body.action,
                amount_minor=amount,
                data={
                    "note": body.note,
                    "original_payment_id": body.original_payment_id,
                    "provenance": "creator_recorded",
                    "currency": row.currency,
                },
            )
            self.db.add(event)
            await self.db.flush()
        self.db.add(
            EngineEvent(
                user_id=self.user_id,
                event_key=f"invoice:{request_key}",
                kind=f"invoice_{body.action}",
                subject_id=row.id,
                data={"note": body.note, "no_external_transfer": True},
            )
        )
        await self.db.flush()
        return await self.view_invoice(row)

    async def revenue(self):
        rows = (await self.db.scalars(select(Invoice).where(Invoice.user_id == self.user_id))).all()
        leads = (
            await self.db.scalars(select(BrandLead).where(BrandLead.user_id == self.user_id))
        ).all()
        totals: dict[str, dict[str, int]] = {}
        for lead in leads:
            currency = lead.data.get("currency", "GBP")
            group = totals.setdefault(
                currency,
                {
                    "expected_minor": 0,
                    "agreed_minor": 0,
                    "invoiced_minor": 0,
                    "received_minor": 0,
                    "outstanding_minor": 0,
                    "overdue_minor": 0,
                },
            )
            group["expected_minor"] += lead.data.get("expected_minor", 0)
            group["agreed_minor"] += lead.data.get("agreed_minor") or 0
        for row in rows:
            view = await self.view_invoice(row)
            group = totals.setdefault(
                row.currency,
                {
                    "expected_minor": 0,
                    "agreed_minor": 0,
                    "invoiced_minor": 0,
                    "received_minor": 0,
                    "outstanding_minor": 0,
                    "overdue_minor": 0,
                },
            )
            if row.status not in {"draft", "cancelled"}:
                group["invoiced_minor"] += view["invoiced_minor"] - view["credited_minor"]
                group["received_minor"] += view["received_minor"]
                if row.status != "written_off":
                    group["outstanding_minor"] += view["balance_minor"]
                if view["status"] == "overdue":
                    group["overdue_minor"] += view["balance_minor"]
        return {"by_currency": totals, "exchange_rates_applied": False, "source": "recorded_facts"}
