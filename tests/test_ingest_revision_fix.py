"""Ingest revision bookkeeping (v5).

The 12:03 PKT live run re-analysed all 4 of the creator's posts even though
the sync found 0 new posts: each ingest_content job paid ~21s of Apify
transcripts plus ~13s of LLM work, serially, for posts that were already
analysed. The cause is revision bookkeeping, not the already_analyzed
shortcut: ``store_analysis`` logged the revision on the EngineEvent but
never wrote it back to the IngestedPost row, and ``analyze_post`` read the
row's revision verbatim, so a row analysed before the revision field
existed carried no revision and the migration endpoint could never tell
an analysed post from an unanalysed one.

These tests pin the fix:
- a complete post returns ``already_analyzed`` before any provider call;
- a pending post with no stored revision is stamped with the current
  REVISION when it is analysed;
- ``store_analysis`` writes the revision onto the row.
"""

from datetime import timedelta
from unittest.mock import AsyncMock

from sqlalchemy import select

from app.models.engine import EngineEvent, IngestedPost
from app.models.entities import User, now
from app.services.ingestion import REVISION, IngestionService
from tests.test_stage_one import media, setup


def reel(index):
    return {
        "id": str(910000000 + index),
        "timestamp": (now() - timedelta(days=index + 1)).isoformat(),
        "media_type": "VIDEO",
        "caption": "Reel caption",
        "like_count": index,
        "permalink": f"https://www.instagram.com/reel/reel{index}/",
    }


async def test_complete_reel_returns_already_analyzed_without_apify(
    harness, monkeypatch
):
    _, factory, redis, _, _ = await setup(harness, monkeypatch, [reel(1)])

    async def _transcripts(self, shortcodes_or_urls):
        raise AssertionError("Apify must not be called for an already-analysed post")

    monkeypatch.setattr(
        "app.services.apify.ApifyService.get_reel_transcripts", _transcripts
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        service = IngestionService(db, user.id, redis)
        await service.synchronize("bootstrap", dispatch=False)
        post = await db.scalar(select(IngestedPost))
        assert post.format == "reel"
        post.data = {
            **post.data,
            "analysis_state": "complete",
            "analysis_result": {"status": "complete"},
        }
        await db.commit()
        result = await service.analyze_post(post.id)
        assert result["status"] == "already_analyzed"
        stored = await db.scalar(select(IngestedPost))
        assert stored.data["analysis_state"] == "complete"
        history = (
            await db.scalars(
                select(EngineEvent).where(EngineEvent.kind == "ingestion_analysis")
            )
        ).all()
        assert history == []
        await db.commit()


async def test_pending_post_without_revision_is_stamped_on_analysis(
    harness, monkeypatch
):
    _, factory, redis, _, _ = await setup(harness, monkeypatch, [media(1)])
    monkeypatch.setattr(
        "app.services.native_visual.review_native",
        AsyncMock(return_value={"status": "unavailable", "unavailable": ["asset"]}),
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        service = IngestionService(db, user.id, redis)
        await service.synchronize("bootstrap", dispatch=False)
        post = await db.scalar(select(IngestedPost))
        assert post.data.get("analysis_revision") == REVISION
        post.data = {
            key: value
            for key, value in post.data.items()
            if key != "analysis_revision"
        }
        await db.commit()
        result = await service.analyze_post(post.id)
        assert result["status"] == "metadata_only"
        stored = await db.scalar(select(IngestedPost))
        assert stored.data["analysis_revision"] == REVISION
        history = (
            await db.scalars(
                select(EngineEvent).where(EngineEvent.kind == "ingestion_analysis")
            )
        ).all()
        assert len(history) == 1
        assert history[0].data["revision"] == REVISION
        await db.commit()


async def test_store_analysis_writes_revision_to_the_row(harness, monkeypatch):
    _, factory, redis, _, _ = await setup(harness, monkeypatch, [media(1)])
    async with factory() as db:
        user = await db.scalar(select(User))
        service = IngestionService(db, user.id, redis)
        await service.synchronize("bootstrap", dispatch=False)
        post = await db.scalar(select(IngestedPost))
        post.data = {
            key: value
            for key, value in post.data.items()
            if key != "analysis_revision"
        }
        result = await service.store_analysis(
            post, {"status": "complete"}, "ingestion-content-v1"
        )
        assert result["revision"] == "ingestion-content-v1"
        stored = await db.scalar(select(IngestedPost))
        assert stored.data["analysis_revision"] == "ingestion-content-v1"
        assert stored.data["analysis_state"] == "complete"
        await db.commit()
