"""Area C: commercial/settings/missing-pages backend-gap contracts."""

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.completion import AdminCompletionRecord, CompletionRecord
from app.models.entities import User
from tests.conftest import register

BASE = "/api/v1"


@pytest.fixture
async def auth(harness):
    client, factory, _redis = harness
    headers, _tokens = await register(client, "commercialcreator")
    return client, factory, headers


async def make_pitch(client, headers):
    response = await client.post(
        f"{BASE}/brands/pitch-drafts/v2", headers=headers,
        json={"brand": "Acme", "subject": "Collab", "body": "Hello Acme team"},
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------- pitch gate


async def test_pitch_send_blocked_when_unapproved(auth):
    client, _factory, headers = auth
    draft = await make_pitch(client, headers)
    assert draft["review_status"] == "pending_review"
    assert draft["auto_send"] is False
    response = await client.post(f"{BASE}/brands/pitch-drafts/v2/{draft['id']}/send",
                                 headers=headers)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PITCH_AUTO_SEND_DISABLED"


async def test_pitch_send_after_approval_records_ready_only(auth):
    client, _factory, headers = auth
    draft = await make_pitch(client, headers)
    reviewed = await client.post(
        f"{BASE}/brands/pitch-drafts/v2/{draft['id']}/review", headers=headers,
        json={"decision": "approve", "body": "Edited hello Acme team"},
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["review_status"] == "approved"
    assert reviewed.json()["body"] == "Edited hello Acme team"
    sent = await client.post(f"{BASE}/brands/pitch-drafts/v2/{draft['id']}/send",
                             headers=headers)
    assert sent.status_code == 200, sent.text
    body = sent.json()
    assert body["status"] == "ready_to_send_by_user"
    assert body["delivery"] == "not_sent"
    assert body["sent_by_system"] is False


async def test_pitch_rejected_still_blocked(auth):
    client, _factory, headers = auth
    draft = await make_pitch(client, headers)
    await client.post(f"{BASE}/brands/pitch-drafts/v2/{draft['id']}/review",
                      headers=headers, json={"decision": "reject"})
    response = await client.post(f"{BASE}/brands/pitch-drafts/v2/{draft['id']}/send",
                                 headers=headers)
    assert response.status_code == 403


async def test_brand_board_and_gate_upgrade_info(auth):
    client, _factory, headers = auth
    await client.post(f"{BASE}/leads/v2", headers=headers,
                      json={"brand": "Acme", "contact_email": "a@acme.example",
                            "status": "won"})
    board = await client.get(f"{BASE}/brands/board?currency=GBP", headers=headers)
    assert board.status_code == 200
    assert board.json()["won"]["count"] == 1
    assert board.json()["currency_filter"] == "GBP"
    gate = await client.get(f"{BASE}/gate/upgrade-info?feature=brand_pitches",
                            headers=headers)
    assert gate.status_code == 200
    assert gate.json()["required_plan_key"] == "pro"
    assert gate.json()["pricing_contract"] == "/public/pricing"


# ---------------------------------------------------------------- leads


async def test_leads_crud_duplicate_and_search(auth):
    client, _factory, headers = auth
    created = await client.post(
        f"{BASE}/leads/v2", headers=headers,
        json={"brand": "Acme", "contact_email": "a@acme.example", "status": "contacted"})
    assert created.status_code == 201, created.text
    lead_id = created.json()["id"]
    duplicate = await client.post(
        f"{BASE}/leads/v2", headers=headers,
        json={"brand": "acme", "contact_email": "A@acme.example"})
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "LEAD_DUPLICATE"
    found = await client.get(f"{BASE}/leads/v2?search=acme&status=contacted",
                             headers=headers)
    assert found.json()["total"] == 1
    patched = await client.patch(f"{BASE}/leads/v2/{lead_id}", headers=headers,
                                 json={"status": "negotiating", "notes": "call Friday"})
    assert patched.json()["status"] == "negotiating"
    got = await client.get(f"{BASE}/leads/v2/{lead_id}", headers=headers)
    assert got.json()["notes"] == "call Friday"
    deleted = await client.delete(f"{BASE}/leads/v2/{lead_id}", headers=headers)
    assert deleted.json()["deleted"] is True
    assert (await client.get(f"{BASE}/leads/v2/{lead_id}", headers=headers)).status_code == 404


async def test_lead_communications_and_pitch_draft_gate(auth):
    client, _factory, headers = auth
    lead = (await client.post(f"{BASE}/leads/v2", headers=headers,
                              json={"brand": "Beta", "contact": "Sam"})).json()
    comm = await client.post(f"{BASE}/leads/v2/{lead['id']}/communications",
                             headers=headers, json={"message": "Intro call done"})
    assert comm.status_code == 201
    assert comm.json()["sent_by_system"] is False
    listed = await client.get(f"{BASE}/leads/v2/{lead['id']}/communications",
                              headers=headers)
    assert listed.json()["total"] == 1
    draft = await client.post(f"{BASE}/leads/v2/{lead['id']}/pitch-draft",
                              headers=headers, json={"body": "Pitch for Beta"})
    assert draft.status_code == 201
    assert draft.json()["review_status"] == "pending_review"
    blocked = await client.post(
        f"{BASE}/brands/pitch-drafts/v2/{draft.json()['id']}/send", headers=headers)
    assert blocked.status_code == 403


# ---------------------------------------------------------------- invoices / revenue


async def make_invoice(client, headers, **overrides):
    payload = {"brand": "Acme", "currency": "GBP", "total_minor": 50000,
               "due_date": "2026-12-01", "status": "issued"}
    payload.update(overrides)
    response = await client.post(f"{BASE}/invoices/v2", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def test_invoice_summary_overdue_and_filters(auth):
    client, _factory, headers = auth
    await make_invoice(client, headers)  # due 2026-12-01, issued -> overdue by test date logic
    await make_invoice(client, headers, status="paid", total_minor=30000)
    summary = await client.get(f"{BASE}/invoices/v2/summary", headers=headers)
    assert summary.status_code == 200
    bucket = summary.json()["by_currency"][0]
    assert bucket["currency"] == "GBP"
    assert bucket["paid_minor"] == 30000
    assert bucket["outstanding_minor"] == 50000
    listed = await client.get(f"{BASE}/invoices/v2?status=paid&brand=Acme", headers=headers)
    assert listed.json()["total"] == 1


async def test_invoice_draft_edit_allowed_issued_edit_blocked(auth):
    client, _factory, headers = auth
    draft = await make_invoice(client, headers, status="draft")
    edited = await client.patch(f"{BASE}/invoices/v2/{draft['id']}", headers=headers,
                                json={"total_minor": 60000})
    assert edited.status_code == 200
    assert edited.json()["total_minor"] == 60000
    issued = await make_invoice(client, headers, status="issued")
    blocked = await client.patch(f"{BASE}/invoices/v2/{issued['id']}", headers=headers,
                                 json={"total_minor": 1})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "INVOICE_ISSUED_LOCKED"
    paid = await client.patch(f"{BASE}/invoices/v2/{issued['id']}", headers=headers,
                              json={"status": "paid"})
    assert paid.json()["status"] == "paid"
    assert paid.json()["paid_at"]


async def test_invoice_pdf_and_remind(auth):
    client, _factory, headers = auth
    invoice = await make_invoice(client, headers)
    pdf = await client.get(f"{BASE}/invoices/v2/{invoice['id']}/pdf", headers=headers)
    assert pdf.status_code == 200
    assert pdf.headers["content-type"].startswith("application/pdf")
    assert pdf.content.startswith(b"%PDF")
    remind = await client.post(f"{BASE}/invoices/v2/{invoice['id']}/remind", headers=headers)
    assert remind.status_code == 200
    assert remind.json()["email_sent"] is False
    inbox = await client.get(f"{BASE}/notifications/inbox", headers=headers)
    assert inbox.json()["unread"] >= 1


async def test_revenue_aggregate_and_csv(auth):
    client, _factory, headers = auth
    await make_invoice(client, headers, status="paid", total_minor=30000)
    await make_invoice(client, headers, status="issued", total_minor=99999)
    revenue = await client.get(f"{BASE}/revenue/v2", headers=headers)
    assert revenue.status_code == 200
    assert revenue.json()["paid_invoice_count"] == 1
    assert revenue.json()["totals_by_currency_minor"] == {"GBP": 30000}
    assert revenue.json()["by_source"][0]["source"] == "brand_deal"
    export = await client.get(f"{BASE}/revenue/v2/export.csv", headers=headers)
    assert export.status_code == 200
    assert "total_minor" in export.text
    assert "30000" in export.text


async def test_revenue_forecast_honest_unavailable(auth):
    client, _factory, headers = auth
    await make_invoice(client, headers, status="paid")
    forecast = await client.get(f"{BASE}/revenue/v2/forecast?currency=GBP", headers=headers)
    assert forecast.status_code == 200
    assert forecast.json()["status"] == "unavailable"
    assert forecast.json()["forecast"] == []
    assert forecast.json()["confidence"] is None


# ---------------------------------------------------------------- notifications


async def test_notifications_preferences_inbox_read_test(auth):
    client, _factory, headers = auth
    prefs = await client.put(f"{BASE}/notifications/preferences", headers=headers,
                             json={"email": False})
    assert prefs.json()["preferences"]["email"] is False
    assert prefs.json()["preferences"]["in_app"] is True
    got = await client.get(f"{BASE}/notifications/preferences", headers=headers)
    assert got.json()["preferences"]["email"] is False
    test = await client.post(f"{BASE}/notifications/test", headers=headers)
    assert test.status_code == 201
    assert test.json()["delivery"] == "inbox_only"
    inbox = await client.get(f"{BASE}/notifications/inbox?unread_only=true", headers=headers)
    assert inbox.json()["unread"] == 1
    read = await client.post(f"{BASE}/notifications/{test.json()['id']}/read", headers=headers)
    assert read.json()["status"] == "read"


# ---------------------------------------------------------------- password reset


async def test_password_reset_no_enumeration_token_not_returned(auth, monkeypatch):
    client, factory, _headers = auth
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_FROM", raising=False)
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "commercialcreator"))
        user.email = "creator@example.com"
        await db.commit()
    known = await client.post(f"{BASE}/auth/password-reset/request",
                              json={"email": "creator@example.com"})
    unknown = await client.post(f"{BASE}/auth/password-reset/request",
                                json={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()
    assert known.json()["delivery"] == "not_configured"
    assert "token" not in known.text.casefold()


async def test_password_reset_confirm_updates_password_hash(auth):
    client, factory, _headers = auth
    token = "known-test-reset-token-value"
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "commercialcreator"))
        user_id = user.id
        db.add(CompletionRecord(
            user_id=user_id, kind="bgc_password_reset",
            key=hashlib.sha256(token.encode()).hexdigest(), status="pending",
            origin="system",
            payload={"expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                     "used": False},
        ))
        await db.commit()
    bad = await client.post(f"{BASE}/auth/password-reset/confirm",
                            json={"token": "wrong", "new_password": "new-password-123"})
    assert bad.status_code == 400
    ok = await client.post(f"{BASE}/auth/password-reset/confirm",
                           json={"token": token, "new_password": "new-password-123"})
    assert ok.status_code == 200, ok.text
    async with factory() as db:
        user = await db.get(User, user_id)
        assert user.password_hash
        assert "new-password-123" not in user.password_hash
    reused = await client.post(f"{BASE}/auth/password-reset/confirm",
                               json={"token": token, "new_password": "another-password"})
    assert reused.status_code == 400


# ---------------------------------------------------------------- legal / public


async def test_legal_documents_and_consent_version(auth):
    client, _factory, headers = auth
    docs = await client.get(f"{BASE}/legal/documents")
    assert {d["slug"] for d in docs.json()["documents"]} == {"terms", "privacy"}
    terms = await client.get(f"{BASE}/legal/documents/terms")
    version = terms.json()["version"]
    assert terms.json()["content"]
    consent = await client.post(f"{BASE}/legal/consent", headers=headers,
                                json={"slug": "terms", "version": version})
    assert consent.status_code == 201
    assert consent.json()["version"] == version
    mismatch = await client.post(f"{BASE}/legal/consent", headers=headers,
                                 json={"slug": "terms", "version": "old"})
    assert mismatch.status_code == 409
    status = await client.get(f"{BASE}/legal/data-deletion-status", headers=headers)
    assert status.json()["status"] == "no_request"


async def test_public_landing_flags_and_pricing_honest(auth):
    client, _factory, _headers = auth
    landing = await client.get(f"{BASE}/public/landing")
    claims = {c["feature"]: c for c in landing.json()["claims"]}
    assert claims["tiktok_analysis"]["availability"] == "release_1"
    assert claims["marketplace"]["gated"] is True
    assert claims["instagram_analysis"]["gated"] is False
    pricing = await client.get(f"{BASE}/public/pricing")
    assert pricing.status_code == 200
    assert pricing.json()["status"] in {"ok", "no_plans_configured"}
    if pricing.json()["status"] == "no_plans_configured":
        assert pricing.json()["plans"] == []
    waitlist = await client.post(f"{BASE}/public/waitlist",
                                 json={"email": "fan@example.com"})
    assert waitlist.json()["status"] == "joined"
    again = await client.post(f"{BASE}/public/waitlist",
                              json={"email": "fan@example.com"})
    assert again.json()["status"] == "already_on_waitlist"


# ---------------------------------------------------------------- admin


@pytest.fixture
def admin_headers(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin-key")
    get_settings.cache_clear()
    yield {"X-Admin-Key": "test-admin-key"}
    get_settings.cache_clear()


async def test_admin_auth_required(auth):
    client, _factory, headers = auth
    response = await client.get(f"{BASE}/admin/sla-report", headers=headers)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ADMIN_REQUIRED"


async def test_admin_sla_honest_no_data_and_contracts(auth, admin_headers):
    client, _factory, _headers = auth
    sla = await client.get(f"{BASE}/admin/sla-report", headers=admin_headers)
    assert sla.status_code == 200, sla.text
    assert sla.json()["evidence"] == "no_data"
    assert all(m["status"] == "no_data" and m["met"] is None for m in sla.json()["metrics"])
    targets = {t["metric"]: t["target"] for t in sla.json()["targets"]}
    assert targets["sync_freshness_minutes"] == 15
    cost = await client.get(f"{BASE}/admin/cost-report", headers=admin_headers)
    assert cost.json()["label"] == "honest_estimate_no_measured_costs_yet"
    assert cost.json()["approach_a"]["measured_total_minor"] is None
    session = await client.get(f"{BASE}/admin/session-contract", headers=admin_headers)
    assert session.json()["admin_auth"].startswith("X-Admin-Key")
    corpus = await client.get(f"{BASE}/admin/leader-corpus-target", headers=admin_headers)
    assert corpus.json()["target_per_subcategory"] == {"min": 10, "max": 15}
    acceptance = await client.get(f"{BASE}/admin/acceptance-results", headers=admin_headers)
    assert acceptance.json()["evidence"] == "no_acceptance_results_recorded"


async def test_admin_failed_jobs_and_manual_retry(auth, admin_headers):
    client, factory, _headers = auth
    async with factory() as db:
        job = AdminCompletionRecord(kind="bgc_failed_job", key="job-1", status="failed",
                                    origin="system", payload={"error": "boom"})
        db.add(job)
        await db.commit()
        job_id = job.id
    listed = await client.get(f"{BASE}/admin/failed-jobs", headers=admin_headers)
    assert listed.json()["total"] == 1
    retry = await client.post(f"{BASE}/admin/jobs/{job_id}/manual-retry",
                              headers=admin_headers)
    assert retry.status_code == 200
    assert retry.json()["status"] == "retry_requested"
    assert retry.json()["retry_count"] == 1


# ---------------------------------------------------------------- reports


async def test_reports_weekly_learning_and_confidence(auth):
    client, factory, headers = auth
    empty = await client.get(f"{BASE}/reports/v2", headers=headers)
    assert empty.json()["evidence"] == "no_reports_yet"
    generated = await client.post(f"{BASE}/reports/v2/weekly/generate", headers=headers)
    assert generated.status_code == 201, generated.text
    assert generated.json()["evidence"] == "honest_empty"
    report_id = generated.json()["id"]
    got = await client.get(f"{BASE}/reports/v2/{report_id}", headers=headers)
    assert got.json()["type"] == "weekly"
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "commercialcreator"))
        for stage in ("recommendation", "published", "performance", "learned"):
            db.add(CompletionRecord(user_id=user.id, kind="bgc_learning_loop",
                                    status=stage, payload={"stage": stage, "note": stage}))
        db.add(CompletionRecord(user_id=user.id, kind="bgc_confidence", status="active",
                                payload={"confidence": 0.7, "subject": "niche"}))
        await db.commit()
    loop = await client.get(f"{BASE}/reports/v2/learning-loop", headers=headers)
    assert loop.json()["counts"] == {"recommendation": 1, "published": 1,
                                     "performance": 1, "learned": 1}
    progression = await client.get(f"{BASE}/reports/v2/confidence-progression",
                                   headers=headers)
    assert progression.json()["points"][0]["confidence"] == 0.7


# ---------------------------------------------------------------- marketplace / settings


async def test_marketplace_dispute_review_and_status(auth, monkeypatch):
    client, _factory, headers = auth
    monkeypatch.delenv("STRIPE_CONNECT_CLIENT_ID", raising=False)
    contract = await client.get(f"{BASE}/marketplace/creator-contract", headers=headers)
    assert contract.json()["payouts"] == "env_gated"
    review = await client.post(f"{BASE}/marketplace/review-requests", headers=headers,
                               json={"brand": "Acme", "message": "please review"})
    assert review.status_code == 201
    dispute = await client.post(f"{BASE}/marketplace/disputes", headers=headers,
                                json={"reason": "late payment", "amount_minor": 1000})
    assert dispute.status_code == 201
    assert dispute.json()["status"] == "open"
    status = await client.get(f"{BASE}/marketplace/status-v2", headers=headers)
    assert status.json()["payouts_enabled"] is False
    assert status.json()["payout_delivery"] == "not_configured"


async def test_registry_tiktok_r1_and_settings_extras(auth):
    client, _factory, headers = auth
    registry = await client.get(f"{BASE}/platforms/registry-v2", headers=headers)
    platforms = {p["key"]: p for p in registry.json()["platforms"]}
    assert platforms["tiktok"]["release"] == "R1"
    assert platforms["instagram"]["release"] == "R1"
    for key in ("youtube", "linkedin", "x"):
        assert platforms[key]["release"] == "R2"
        assert platforms[key]["status"] == "coming_soon"
    correction = await client.post(
        f"{BASE}/settings/niche-correction", headers=headers,
        json={"previous_niche": "fitness", "corrected_niche": "motivational"})
    assert correction.status_code == 201
    assert "overrides inferred niche" in correction.json()["effect_rule"]
    receipt = await client.get(f"{BASE}/settings/deletion-receipt", headers=headers)
    assert receipt.json()["retention"]["raw_media_days"] == 30
    assert receipt.json()["retention"]["comments_days"] == 90
