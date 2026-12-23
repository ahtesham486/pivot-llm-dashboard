from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.models.entities import User
from app.schemas.niches import NicheLabels
from app.services.generation import GenerationService
from app.services.niches import distribution, refresh_mix
from tests.conftest import register


def label(source, category, quote):
    return {
        "source_id": source,
        "category": category,
        "support_quote": quote,
        "model_confidence": "medium",
    }


def test_sample_shares_include_unknown_and_round_to_exact_total():
    result = NicheLabels(
        labels=[
            label("a", "tech", "AI"),
            label("b", "food", "rice"),
            label("c", "unclassified", None),
        ]
    )
    shares = distribution(result.labels)
    assert sum(round(row["share_percent"] * 100) for row in shares) == 10000
    assert sum(row["posts"] for row in shares) == 3
    assert any(row["category"] == "unclassified" for row in shares)


@pytest.mark.parametrize(
    "labels",
    [
        [label("a", "tech", "invented quote")],
        [label("other", "tech", "AI")],
        [label("a", "tech", "AI"), label("a", "tech", "AI")],
    ],
)
def test_niche_labels_reject_wrong_quote_missing_source_and_duplicates(labels):
    with pytest.raises(ValidationError):
        NicheLabels.model_validate(
            {"labels": labels}, context={"source": {"posts": [{"id": "a", "text": "AI tools"}]}}
        )


async def test_inferred_mix_caches_owned_source_snapshot_and_is_tenant_isolated(
    harness, monkeypatch
):
    client, factory, _ = harness
    headers, _ = await register(client)
    evidence = [
        {"id": "post-a", "caption": "AI tools tutorial", "transcript": None},
        {"id": "post-b", "caption": "Rice recipe", "transcript": None},
    ]
    monkeypatch.setattr(GenerationService, "evidence", AsyncMock(return_value=evidence))
    generate = AsyncMock(
        return_value=NicheLabels(
            labels=[label("post-a", "Tech", "AI tools"), label("post-b", "Food", "Rice")]
        )
    )
    monkeypatch.setattr("app.services.llm.LLMClient.generate", generate)
    async with factory() as db:
        user = await db.scalar(select(User))
        result = await refresh_mix(db, user.id)
        await db.commit()
        repeated = await refresh_mix(db, user.id)
        assert repeated == result
    assert generate.await_count == 1
    response = await client.get("/api/v1/creator/niche-mix", headers=headers)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["sample_count"] == 2
    assert {row["category"]: row["share_percent"] for row in data["distribution"]} == {
        "food": 50,
        "tech": 50,
    }
    assert data["confidence_calibrated"] is False
    other, _ = await register(client, "other-niche")
    assert (await client.get("/api/v1/creator/niche-mix", headers=other)).json()["data"] is None
