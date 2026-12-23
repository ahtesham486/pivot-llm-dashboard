import hashlib
import hmac

from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.engine import AudienceRequest, CommentRecord
from app.schemas.comments import CommentLabels, RequestClusters
from app.services.engine_policy import fingerprint
from app.services.llm import LLMClient

# Client spec: never collect/analyse more than 400 comments per post.
COMMENT_HARD_CAP = 400


def balanced_comment_sample(comments, seed, limit=COMMENT_HARD_CAP):
    """Deterministic balanced sample, at most ``limit`` (hard-capped at 400).

    Excludes creator-owned, hidden and spam comments. When the eligible
    population exceeds the limit the sample is ~37.5% highly-liked, 25%
    most-recent and the remainder a stable hash-ordered draw, so repeat
    runs over the same population pick the same comments regardless of
    input order. At the default limit this matches the historical
    150 liked / 100 recent / 150 remainder split.
    """
    import hashlib

    limit = max(0, min(int(limit), COMMENT_HARD_CAP))
    eligible = [
        c for c in comments if not any(c.get(k) for k in ("creator", "hidden", "spam"))
    ]
    items = list({str(c["id"]): c for c in eligible}.values())

    def stable(c):
        return hashlib.sha256(f"{seed}:{c['id']}".encode()).hexdigest()

    if len(items) <= limit:
        return sorted(items, key=stable)
    if not all(c.get("likes") is not None for c in items):
        return sorted(items, key=stable)[:limit]
    liked_n = round(limit * 0.375)
    recent_n = round(limit * 0.25)
    liked = sorted(items, key=lambda c: (-c["likes"], str(c["id"])))[:liked_n]
    selected = {str(c["id"]) for c in liked}
    recent = sorted(
        [c for c in items if str(c["id"]) not in selected],
        key=lambda c: (c.get("created_at", ""), str(c["id"])),
        reverse=True,
    )[:recent_n]
    selected.update(str(c["id"]) for c in recent)
    remainder = sorted(
        [c for c in items if str(c["id"]) not in selected], key=stable
    )[: limit - len(liked) - len(recent)]
    return liked + recent + remainder


class CommentService:
    def __init__(self, db, user_id, run_id=None, redis=None):
        self.db, self.user_id = db, user_id
        self.redis = redis
        self.llm = LLMClient(db, user_id, run_id)

    def pseudonym(self, account_id):
        secret = get_settings().app_secret_key.get_secret_value().encode()
        return hmac.new(secret, f"{self.user_id}:{account_id}".encode(), hashlib.sha256).hexdigest()

    async def ingest(self, post_id, body, prehashed=False):
        for comment in body.comments:
            row = await self.db.scalar(
                select(CommentRecord).where(
                    CommentRecord.user_id == self.user_id,
                    CommentRecord.post_id == post_id,
                    CommentRecord.external_id == comment.id,
                )
            )
            if comment.creator or comment.hidden or comment.spam:
                if row:
                    row.deleted, row.text, row.classification = True, "", {}
                continue
            if not row:
                row = CommentRecord(
                    user_id=self.user_id,
                    post_id=post_id,
                    external_id=comment.id,
                    account_pseudonym=comment.account_id
                    if prehashed
                    else self.pseudonym(comment.account_id),
                    text=comment.text,
                    likes=comment.likes,
                    published_at=comment.created_at,
                    classification={},
                    deleted=False,
                )
                self.db.add(row)
            else:
                if row.text != comment.text:
                    row.classification = {}
                row.text, row.likes, row.deleted = comment.text, comment.likes, False
        await self.db.flush()
        return {
            "post_id": post_id,
            "imported": len(body.comments),
            "provenance": "creator_import",
            "completeness": body.completeness,
            "identity_storage": "account_scoped_pseudonyms",
        }

    async def collect(self, shortcode):
        from datetime import datetime, timedelta

        from app.models.engine import EngineEvent
        from app.models.entities import InstagramAccount, Reel, now
        from app.schemas.comments import CommentImport, CommentInput
        from app.services.apify import ApifyService
        from app.services.engine_policy import aware

        account = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.user_id)
        )
        reel = await self.db.scalar(
            select(Reel).where(
                Reel.user_id == self.user_id, Reel.shortcode == shortcode, Reel.owner_type == "self"
            )
        )
        if not account or not reel:
            raise AppError(
                "OWN_POST_REQUIRED", "Collect comments only for this creator's acquired posts", 409
            )
        event_key = f"comments-collected:{shortcode}"
        collected = await self.db.scalar(
            select(EngineEvent).where(
                EngineEvent.user_id == self.user_id, EngineEvent.event_key == event_key
            )
        )
        timestamp = reel.data.get("timestamp")
        old = bool(
            timestamp and aware(datetime.fromisoformat(timestamp)) < now() - timedelta(days=30)
        )
        if old and collected:
            return {"post_id": shortcode, "status": "frozen_older_than_30_days", "collected": False}
        scraper = ApifyService(self.db, self.user_id, None)
        # Collector receives Redis from its orchestrator; never create a second
        # client with unaudited connection settings.
        if self.redis is None:
            raise AppError("QUEUE_UNAVAILABLE", "Comment collection requires a worker context", 503)
        scraper.redis, scraper.creator_username = self.redis, account.username
        limit = min(scraper.settings.comment_collection_limit, COMMENT_HARD_CAP)
        rows = await scraper.scrape(
            scraper.settings.apify_comment_actor,
            {"directUrls": [f"https://www.instagram.com/reel/{shortcode}/"], "resultsLimit": limit},
            "comment",
            limit,
        )
        body = CommentImport(
            comments=[
                CommentInput(
                    id=c["id"],
                    account_id=c["account_pseudonym"],
                    text=c["text"],
                    likes=c.get("likes"),
                    created_at=c["created_at"],
                    creator=c.get("creator", False),
                )
                for c in rows
            ],
            post_caption=reel.data.get("caption", ""),
            completeness="partial" if len(rows) >= limit else "complete",
        )
        result = await self.ingest(shortcode, body, prehashed=True)
        result["provenance"] = "apify"
        if collected:
            collected.data = {**result, "last_collected_at": now().isoformat()}
        else:
            self.db.add(
                EngineEvent(
                    user_id=self.user_id,
                    event_key=event_key,
                    kind="comments_collected",
                    subject_id=shortcode,
                    data={**result, "last_collected_at": now().isoformat()},
                )
            )
        await self.db.commit()
        return result

    async def classify(self, post_id, caption=""):
        rows = (
            await self.db.scalars(
                select(CommentRecord).where(
                    CommentRecord.user_id == self.user_id,
                    CommentRecord.post_id == post_id,
                    CommentRecord.deleted.is_(False),
                )
            )
        ).all()
        chosen = balanced_comment_sample(
            [
                {"id": r.id, "likes": r.likes, "created_at": r.published_at.isoformat()}
                for r in rows
            ],
            f"{self.user_id}:{post_id}",
        )
        by_id = {r.id: r for r in rows}
        pending = [by_id[c["id"]] for c in chosen if not by_id[c["id"]].classification]
        for offset in range(0, len(pending), 50):
            batch = pending[offset : offset + 50]
            result = await self.llm.generate(
                "comment_labels",
                {
                    "post_caption": caption,
                    "comments": [{"id": r.id, "text": r.text} for r in batch],
                },
                CommentLabels,
            )
            labels = {r.id: r for r in result.labels}
            if set(labels) != {r.id for r in batch} or len(labels) != len(result.labels):
                raise AppError(
                    "COMMENT_LABEL_MISMATCH",
                    "Every selected comment must have exactly one label",
                    502,
                )
            for row in batch:
                label = labels[row.id].model_dump()
                if label["confidence"] < 0.70 or label["sarcasm_uncertain"]:
                    label["sentiment"], label["target"] = "unclear", "unclear"
                row.classification = label
            await self.db.commit()
        selected = [by_id[c["id"]] for c in chosen]
        negative = sum(
            r.classification.get("sentiment") == "negative"
            and r.classification.get("target") in {"creator", "post"}
            for r in selected
        )
        usable = sum(r.classification.get("sentiment") != "unclear" for r in selected)
        return {
            "post_id": post_id,
            "eligible_population": len(rows),
            "sample_size": len(selected),
            "usable_labels": usable,
            "creator_post_negative_labels": negative,
            "classification_coverage": usable / len(selected) if selected else None,
            "population_negative_estimate": None,
            "confirmed_negative": None,
            "limitations": [
                "Raw sample counts are not stratification-weighted population estimates.",
                "Confirmed audience/negative labels await the approved estimator/minimum-sample policy.",
                "Comment likes measure attention, not agreement.",
            ],
        }

    async def requests(self, post_id):
        rows = (
            await self.db.scalars(
                select(CommentRecord).where(
                    CommentRecord.user_id == self.user_id,
                    CommentRecord.post_id == post_id,
                    CommentRecord.deleted.is_(False),
                )
            )
        ).all()
        eligible = [
            r
            for r in rows
            if r.classification.get("intent") == "request"
            and r.classification.get("confidence", 0) >= 0.70
            and r.classification.get("request_summary")
        ]
        if not eligible:
            return {"groups": []}
        result = await self.llm.generate(
            "request_clusters",
            {
                "requests": [
                    {"id": r.id, "summary": r.classification["request_summary"]} for r in eligible
                ]
            },
            RequestClusters,
        )
        by_id = {r.id: r for r in eligible}
        groups: list[dict] = []
        seen: set[str] = set()
        for group in result.groups:
            ids = set(group.comment_ids)
            if ids - set(by_id) or ids.intersection(seen):
                raise AppError(
                    "REQUEST_SUPPORT_MISMATCH",
                    "Request groups referenced missing/duplicate support",
                    502,
                )
            seen.update(ids)
            accounts = {by_id[i].account_pseudonym for i in ids}
            if len(accounts) < 5:
                continue
            signature = fingerprint(sorted(ids))
            existing = (
                await self.db.scalars(
                    select(AudienceRequest).where(AudienceRequest.user_id == self.user_id)
                )
            ).all()
            row = next((g for g in existing if g.data.get("signature") == signature), None)
            if not row:
                row = AudienceRequest(
                    user_id=self.user_id,
                    topic=group.topic[:500],
                    status="open",
                    support_ids=sorted(ids),
                    data={
                        "signature": signature,
                        "distinct_accounts": len(accounts),
                        "answer_events": [],
                    },
                )
                self.db.add(row)
                await self.db.flush()
            groups.append(
                {
                    "id": row.id,
                    "topic": row.topic,
                    "support_accounts": len(accounts),
                    "status": row.status,
                }
            )
        return {"groups": sorted(groups, key=lambda x: -x["support_accounts"])[:3]}
