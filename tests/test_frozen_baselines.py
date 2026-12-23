from datetime import timedelta

from sqlalchemy import select

from app.models.engine import Outcome, Publication
from app.models.entities import InstagramAccount, User, now
from app.services.baselines import freeze_reference
from app.services.metric_refresh import track_owned_post
from tests.conftest import register


async def test_reference_uses_only_prior_same_account_format_mature_facts_and_freezes(harness):
    client, factory, _ = harness
    await register(client)
    instant = now()
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(select(InstagramAccount))
        account.created_at = instant - timedelta(days=40)
        observations = []
        for index, (fmt, offset, provenance, value, age) in enumerate(
            [
                ("reel", -24, "meta", 100, 7.1),
                ("carousel", -24, "meta", 9000, 7.1),
                ("reel", 1, "meta", 8000, 7.1),
                ("reel", -24, "creator_recorded", 7000, 7.1),
                ("reel", -24, "meta", 6000, 9),
            ]
        ):
            observed = instant + timedelta(hours=offset)
            post = Publication(
                user_id=user.id,
                platform_post_id=str(123456780 + index),
                published_at=observed - timedelta(days=age),
                origin="unknown",
                verified=True,
                baseline={},
                data={
                    "account_id": account.id,
                    "provider_user_id": account.ig_user_id,
                    "format": fmt,
                },
            )
            db.add(post)
            await db.flush()
            observation = Outcome(
                user_id=user.id,
                publication_id=post.id,
                checkpoint="d7",
                observed_at=observed,
                data={
                    "provenance": provenance,
                    "measurement_version": "measurement-v1",
                    "mature": True,
                    "metrics": {"play_count": value, "likes_count": 10},
                },
            )
            db.add(observation)
            observations.append(observation)
        await db.commit()
        reference = await freeze_reference(db, user.id, account.id, instant, "reel")
        assert reference["sample_count"] == 1
        assert reference["median_views"] == 100
        assert reference["metrics"]["play_count"]["sample_count"] == 1
        assert reference["causal_control"] is False
        published = await track_owned_post(
            db,
            account,
            {"id": "123456799", "timestamp": instant.isoformat(), "media_type": "VIDEO"},
            instant,
        )
        await db.commit()
        assert published.baseline["median_views"] == 100
        observations[0].data = {
            "provenance": "meta",
            "mature": True,
            "metrics": {"play_count": 9999},
        }
        await db.commit()
        await db.refresh(published)
        assert published.baseline["median_views"] == 100
