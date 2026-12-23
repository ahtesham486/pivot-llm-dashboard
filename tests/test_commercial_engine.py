from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import Entitlement, Invoice, PaymentEvent
from app.models.entities import User, now
from app.schemas.commercial import InvoiceActionInput, InvoiceInput, LeadInput, LeadStageInput
from app.services.commercial import CommercialService
from tests.conftest import register


async def test_invoice_partial_payment_refund_credit_and_revenue(harness):
    client, factory, _ = harness
    await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        service = CommercialService(db, user.id)
        lead = await service.create_lead(
            LeadInput(brand_name="Acme", opportunity_type="paid", expected_minor=20000)
        )
        with pytest.raises(AppError):
            await service.change_stage(lead.id, LeadStageInput(stage="agreed", agreed_minor=20000))
        await service.change_stage(
            lead.id, LeadStageInput(stage="agreed", agreed_minor=20000, confirmed=True)
        )
        invoice = await service.create_invoice(
            InvoiceInput(
                lead_id=lead.id,
                currency="GBP",
                due_date=now().date() + timedelta(days=7),
                items=[{"description": "Reel", "quantity": 2, "unit_minor": 10000}],
                creator_billing="Creator",
                brand_billing="Acme",
            )
        )
        assert invoice["status"] == "draft"
        assert invoice["invoiced_minor"] == 20000
        identifier = invoice["id"]
        issued = await service.invoice_action(
            identifier, InvoiceActionInput(action="issue"), "issue-001"
        )
        assert issued["status"] == "sent"
        paid = await service.invoice_action(
            identifier, InvoiceActionInput(action="payment", amount_minor=5000), "payment-001"
        )
        assert paid["status"] == "part_paid" and paid["balance_minor"] == 15000
        original = await db.scalar(select(PaymentEvent).where(PaymentEvent.kind == "payment"))
        await service.invoice_action(
            identifier,
            InvoiceActionInput(action="refund", amount_minor=2000, original_payment_id=original.id),
            "refund-001",
        )
        await service.invoice_action(
            identifier, InvoiceActionInput(action="credit_note", amount_minor=7000), "credit-001"
        )
        await db.commit()
        row = await db.get(Invoice, identifier)
        view = await service.view_invoice(row)
        assert view["received_minor"] == 3000
        assert view["balance_minor"] == 10000
        assert row.data["issued_snapshot"]["total_minor"] == 20000
        totals = (await service.revenue())["by_currency"]["GBP"]
        assert totals["agreed_minor"] == 20000
        assert totals["received_minor"] == 3000
        assert totals["outstanding_minor"] == 10000
        with pytest.raises(AppError):
            await service.invoice_action(
                identifier, InvoiceActionInput(action="payment", amount_minor=10001), "excess-001"
            )
        with pytest.raises(AppError):
            await service.invoice_action(
                identifier,
                InvoiceActionInput(
                    action="refund", amount_minor=3001, original_payment_id=original.id
                ),
                "excess-002",
            )
        written = await service.invoice_action(
            identifier, InvoiceActionInput(action="write_off"), "writeoff-001"
        )
        assert written["status"] == "written_off" and written["received_minor"] == 3000


async def test_premium_enforced_on_api_and_duplicate_finance_request(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    assert (await client.get("/api/v1/commercial/revenue", headers=headers)).status_code == 403
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(
            Entitlement(
                user_id=user.id,
                plan_key="brand",
                data={"features": ["creator", "planner", "brand_outreach"]},
            )
        )
        await db.commit()
    body = {
        "currency": "USD",
        "due_date": str(now().date() + timedelta(days=1)),
        "items": [{"description": "Video", "quantity": 1, "unit_minor": 10000}],
        "creator_billing": "Creator",
        "brand_billing": "Brand",
    }
    response = await client.post(
        "/api/v1/commercial/invoices",
        json=body,
        headers={**headers, "Idempotency-Key": "invoice-create-001"},
    )
    assert response.status_code == 201, response.text
    repeated = await client.post(
        "/api/v1/commercial/invoices",
        json=body,
        headers={**headers, "Idempotency-Key": "invoice-create-001"},
    )
    assert response.json()["id"] == repeated.json()["id"]
    async with factory() as db:
        assert len((await db.scalars(select(Invoice))).all()) == 1


async def test_duplicate_brand_requires_previous_approach_acknowledgment(harness):
    client, factory, _ = harness
    await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        service = CommercialService(db, user.id)
        await service.create_lead(LeadInput(brand_name="Acme", opportunity_type="gifted"))
        with pytest.raises(AppError):
            await service.create_lead(LeadInput(brand_name=" ACME ", opportunity_type="paid"))


async def test_expired_entitlement_blocks_engine_jobs(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(
            Entitlement(
                user_id=user.id,
                plan_key="expired",
                expires_at=now() - timedelta(hours=1),
                data={"features": ["creator", "daily3"]},
            )
        )
        await db.commit()
    response = await client.post(
        "/api/v1/daily3/generate", headers={**headers, "Idempotency-Key": "expired-daily-001"}
    )
    assert response.status_code == 403, response.text
