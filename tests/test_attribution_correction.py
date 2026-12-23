from datetime import timedelta

from sqlalchemy import select

from app.models.engine import EngineEvent, Publication
from app.models.entities import InstagramAccount, User, now
from app.services.versions import VersionService
from tests.conftest import register
from tests.test_engine import idea_seed


async def test_publication_correction_requires_confirmation_exact_owned_version_and_preserves_baseline(
    harness,
):
    client, factory, _ = harness
    headers, _ = await register(client)
    idea_id = await idea_seed(factory)
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(select(InstagramAccount))
        account.created_at = now() - timedelta(days=30)
        _, state = await VersionService(db, user.id).state(idea_id)
        state.metadata_json = {"daily_date": str(now().date())}
        row = Publication(
            user_id=user.id,
            platform_post_id="123456789",
            origin="unknown",
            verified=True,
            published_at=now(),
            baseline={"sample_count": 0, "maturity_known": False},
            data={"account_id": account.id},
        )
        db.add(row)
        await db.commit()
        publication_id = row.id
    body = {"confirmed": True, "idea_id": idea_id, "version": 1}
    path = f"/api/v1/publications/{publication_id}/attribution"
    request_headers = {**headers, "Idempotency-Key": "correct-published-match"}
    response = await client.patch(path, headers=request_headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["origin"] == "daily3_untouched"
    assert response.json()["issued_reports_rewritten"] is False
    assert (await client.patch(path, headers=request_headers, json=body)).json() == response.json()
    invalid = await client.patch(
        path,
        headers={**headers, "Idempotency-Key": "wrong-publication-version"},
        json={**body, "version": 999},
    )
    assert invalid.status_code == 404
    unconfirmed = await client.patch(
        path,
        headers={**headers, "Idempotency-Key": "unconfirmed-correction"},
        json={**body, "confirmed": False},
    )
    assert unconfirmed.status_code == 422
    async with factory() as db:
        row = await db.get(Publication, publication_id)
        assert row.baseline == {"sample_count": 0, "maturity_known": False}
        assert (
            len(
                (
                    await db.scalars(
                        select(EngineEvent).where(
                            EngineEvent.kind == "publication_attribution_corrected"
                        )
                    )
                ).all()
            )
            == 1
        )
    other, _ = await register(client, "other-attribution")
    assert (
        await client.patch(
            path, headers={**other, "Idempotency-Key": "foreign-publication-match"}, json=body
        )
    ).status_code == 404
    listing = (await client.get("/api/v1/publications", headers=other)).json()
    assert listing["items"] == []
