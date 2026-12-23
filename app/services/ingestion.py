"""Instagram-first ingestion. Missing access/history stays explicit; no invented checkpoints."""

import asyncio
import re
from copy import deepcopy
from datetime import datetime, timedelta
from statistics import median

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import owned
from app.core.config import get_settings
from app.core.errors import AppError, ScrapeError
from app.core.security import cipher
from app.models.engine import (
    AccountSync,
    Capability,
    EngineEvent,
    IngestedPost,
    Publication,
    SourceEvidence,
)
from app.models.entities import InstagramAccount, Reel, User, now, uid
from app.services.engine_policy import aware, fingerprint
from app.services.instagram import InstagramService
from app.services.operations import finite_nonnegative

REVISION = "ingestion-content-v1"
PLATFORMS = ["instagram", "tiktok", "facebook", "linkedin", "pinterest", "youtube_shorts"]


async def mark_connection_failure(db, user_id, code):
    """Authoritative token failure must be visible outside the ingestion workflow too."""
    if code != "IG_RECONNECT_REQUIRED":
        return
    service = IngestionService(db, user_id)
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not account:
        return
    state = await service.state(account)
    state.data = {**state.data, "connection_status": "reconnect_required", "reason": code}
    await db.commit()


def post_time(post):
    try:
        stamp = aware(datetime.fromisoformat(post["timestamp"].replace("Z", "+00:00")))
        if stamp > now() + timedelta(minutes=5):
            raise ValueError()
        return stamp
    except (ValueError, KeyError, TypeError):
        raise AppError(
            "MEDIA_TIMESTAMP_INVALID", "Use observed provider publication timestamps", 502
        ) from None


def caption_features(text):
    return {
        "revision": "caption-v1",
        "text": text,
        "fingerprint": fingerprint(text),
        "hashtags": re.findall(r"(?<!\w)#(\w+)", text),
        "mentions": re.findall(r"(?<!\w)@(\w+)", text),
        "word_count": len(text.split()),
        "visual_or_audio_claims": False,
    }


class IngestionService:
    def __init__(self, db, user_id, redis=None, run_id=None):
        self.db, self.user_id, self.redis, self.run_id = db, user_id, redis, run_id

    async def account(self):
        account = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.user_id)
        )
        if not account:
            raise AppError("IG_DISCONNECTED", "Connect Instagram first", 409)
        return account

    async def connection_ready(self, mode: str | None = None):
        """Persist catch-up intent after OAuth; a consent gate never undoes login.

        mode:
        - skip: same Pivot user reconnected the same Instagram — tokens only
        - bootstrap: first link or IG transferred to a new Pivot user — full scrape
        - reconnect / None: default catch-up behavior
        """
        from app.services.queue import create_job

        account = await self.account()
        state = await self.state(account)
        if mode == "skip":
            state.data = {
                **state.data,
                "connection_status": "connected",
                "consecutive_failures": 0,
                "connection_revision": account.profile.get("_connection_revision"),
            }
            await self.db.commit()
            return {"status": "skipped", "reason": "same_account_reconnect"}

        state.data = {**state.data, "connection_status": "pending_sync", "consecutive_failures": 0}
        if mode == "bootstrap":
            # Force a full ingest path for first connect / transferred IG.
            state.data = {
                key: value
                for key, value in state.data.items()
                if key
                not in {
                    "bootstrapped_at",
                    "high_water",
                    "last_sync",
                    "last_reconciliation",
                    "connection_revision",
                }
            }
            state.data["connection_status"] = "pending_sync"
            state.data["consecutive_failures"] = 0
        proofs = (
            await self.db.scalars(
                select(Capability).where(
                    Capability.user_id == self.user_id, Capability.platform == "instagram"
                )
            )
        ).all()
        for proof in proofs:
            proof.status = "unproven"
            proof.data = {
                **proof.data,
                "invalidated_by_connection_revision": account.profile.get("_connection_revision"),
            }
        await self.db.commit()
        sync_mode = mode or (
            "reconnect" if state.data.get("bootstrapped_at") else "bootstrap"
        )
        try:
            job = await create_job(
                self.db,
                self.redis,
                self.user_id,
                "engine",
                {
                    "action": "instagram_sync",
                    "ingestion_admission": True,
                    "input": {"mode": sync_mode, "force": sync_mode == "bootstrap"},
                },
            )
            return {"status": "queued", "job_id": job.id}
        except AppError as exc:
            await self.db.rollback()
            account = await self.account()
            state = await self.state(account)
            state.data = {
                **state.data,
                "connection_status": "sync_deferred",
                "sync_deferred_reason": exc.code,
            }
            await self.db.commit()
            return {"status": "deferred", "reason": exc.code}

    async def state(self, account):
        # Unique key is (account_id, provider_user_id). Do not filter by user_id —
        # reconnect/reassign leaves a prior row and a naive insert becomes
        # UniqueViolation → INTERNAL_ERROR on the OAuth callback.
        state = await self.db.scalar(
            select(AccountSync).where(
                AccountSync.account_id == account.id,
                AccountSync.provider_user_id == account.ig_user_id,
            )
        )
        if state:
            if state.user_id != self.user_id:
                state.user_id = self.user_id
            return state
        state = AccountSync(
            user_id=self.user_id,
            account_id=account.id,
            provider_user_id=account.ig_user_id,
            data={},
        )
        self.db.add(state)
        try:
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            state = await self.db.scalar(
                select(AccountSync).where(
                    AccountSync.account_id == account.id,
                    AccountSync.provider_user_id == account.ig_user_id,
                )
            )
            if not state:
                raise
            if state.user_id != self.user_id:
                state.user_id = self.user_id
        return state

    async def posts(self, account, *, claim_for_user: bool = False, reset_analysis: bool = False):
        # Unique key is (account_id, provider_user_id, media_id). After an IG
        # transfer, rows may still belong to the previous Pivot user — load by
        # account and claim them so bootstrap does not UniqueViolation.
        rows = (
            await self.db.scalars(
                select(IngestedPost)
                .where(
                    IngestedPost.account_id == account.id,
                    IngestedPost.provider_user_id == account.ig_user_id,
                )
                .order_by(IngestedPost.published_at.desc(), IngestedPost.media_id.desc())
            )
        ).all()
        if claim_for_user:
            for row in rows:
                if row.user_id != self.user_id:
                    row.user_id = self.user_id
                    if reset_analysis:
                        data = dict(row.data or {})
                        data["analysis_state"] = "pending"
                        data["caption_analysis_stale"] = True
                        data.pop("analysis_result", None)
                        data["admission"] = "full_analysis"
                        row.data = data
        return rows

    async def synchronize(self, mode="discover", force=False, dispatch=True):
        from app.services.foundation_controls import require_processing

        await require_processing(self.db, self.user_id)
        await self.db.scalar(select(User).where(User.id == self.user_id).with_for_update())
        account = await self.account()
        state = await self.state(account)
        instant = now()
        connection_revision = account.profile.get("_connection_revision")
        if state.data.get("bootstrapped_at") and connection_revision != state.data.get(
            "connection_revision"
        ):
            mode = "reconnect"
        if aware(account.expires_at) <= instant:
            state.data = {
                **state.data,
                "connection_status": "reconnect_required",
                "reason": "token_expired",
            }
            await self.db.commit()
            raise AppError("IG_RECONNECT_REQUIRED", "Reconnect the expired Instagram account", 409)
        last = state.data.get("last_sync")
        if (
            mode == "discover"
            and not force
            and last
            and instant - aware(datetime.fromisoformat(last)) < timedelta(hours=24)
        ):
            return {
                "account_id": account.id,
                "provider_user_id": account.ig_user_id,
                "status": state.data.get("connection_status", "connected"),
                "data": {**state.data, "cached": True},
            }
        try:
            provider = InstagramService()
            native = await provider.media(account, 1000)
            profile = await provider.profile(
                cipher().decrypt(account.encrypted_token.encode()).decode()
            )
            if str(profile.get("user_id")) != account.ig_user_id:
                raise AppError("IG_RECONNECT_REQUIRED", "Provider identity changed", 409)
            account.profile = {**account.profile, **profile, "_observed_at": instant.isoformat()}
        except AppError as exc:
            failures = state.data.get("consecutive_failures", 0) + 1
            reconnect = exc.code == "IG_RECONNECT_REQUIRED" or failures >= 3
            state.data = {
                **state.data,
                "consecutive_failures": failures,
                "connection_status": "reconnect_required"
                if reconnect
                else "temporarily_unavailable",
                "reason": exc.code,
            }
            await self.db.commit()
            raise AppError(
                "IG_RECONNECT_REQUIRED" if reconnect else exc.code,
                "Reconnect Instagram" if reconnect else exc.message,
                409 if reconnect else exc.status,
            ) from None
        if len({str(p.get("id")) for p in native}) != len(native) or any(
            not p.get("id") for p in native
        ):
            raise AppError(
                "MEDIA_SOURCE_INVALID", "Provider listing contains missing or duplicate IDs", 502
            )
        timed = sorted(
            [(p, post_time(p)) for p in native], key=lambda x: (x[1], str(x[0]["id"])), reverse=True
        )
        first = not state.data.get("bootstrapped_at")
        rows = await self.posts(
            account,
            claim_for_user=True,
            reset_analysis=bool(first or force or mode == "bootstrap"),
        )
        # Empty scans cannot erase a previously populated account.
        complete = len(native) < 1000 and (bool(native) or not rows)
        weekly = not state.data.get("last_reconciliation") or instant - aware(
            datetime.fromisoformat(state.data["last_reconciliation"])
        ) >= timedelta(days=7)
        high = state.data.get("high_water")
        cutoff = (
            instant - timedelta(days=30)
            if weekly or not high
            else aware(datetime.fromisoformat(high)) - timedelta(hours=72)
        )
        has_boundary = bool(timed and min(t for _, t in timed) <= cutoff)
        complete = (len(native) < 1000 or has_boundary) and (bool(native) or not rows)
        baseline_complete = (
            len(native) < 1000
            or bool(timed and min(t for _, t in timed) <= instant - timedelta(days=90))
        ) and (bool(native) or not rows)
        lookup = {p.media_id: p for p in rows}
        unseen = [(p, t) for p, t in timed if str(p["id"]) not in lookup]
        owner_limit = get_settings().max_owner_content
        admitted = {
            str(p["id"])
            for p, t in (timed[:owner_limit] if first else unseen[:owner_limit])
        }
        new, changed, restored, removed = [], [], [], []
        admission_rows = []
        for post, published in timed:
            media_id = str(post["id"])
            if not first and mode == "discover" and published < cutoff and media_id not in admitted:
                continue
            fmt = {"CAROUSEL_ALBUM": "carousel", "VIDEO": "reel", "IMAGE": "static"}.get(
                post.get("media_type")
            )
            if not fmt:
                continue
            row = lookup.get(media_id)
            fresh = row is None
            if row is None:
                row = IngestedPost(
                    user_id=self.user_id,
                    account_id=account.id,
                    provider_user_id=account.ig_user_id,
                    media_id=media_id,
                    format=fmt,
                    published_at=published,
                    data={},
                )
                self.db.add(row)
                lookup[media_id] = row
                new.append(media_id)
            previous = row.data or {}
            text = post.get("caption") or ""
            if not fresh and previous.get("caption_fingerprint") != fingerprint(text):
                changed.append(media_id)
            if previous.get("availability") == "removed":
                restored.append(media_id)
            selected = media_id in admitted or previous.get("admission") == "full_analysis"
            row.data = {
                **previous,
                "native": post,
                "availability": "active",
                "admission": "full_analysis" if selected else "metadata_overflow",
                "origin": previous.get("origin", "unknown"),
                "caption_fingerprint": fingerprint(text),
                "caption_features": caption_features(text),
                "caption_analysis_stale": bool(previous.get("analysis_result"))
                and (media_id in changed or previous.get("caption_analysis_stale", False)),
                "caption_version": previous.get("caption_version", 0)
                + (1 if fresh or media_id in changed else 0),
                "analysis_state": previous.get(
                    "analysis_state", "pending" if selected else "metadata_only"
                ),
                "analysis_revision": previous.get("analysis_revision", REVISION),
                "observed_at": instant.isoformat(),
            }
            from app.services.metric_refresh import track_owned_post

            publication = await track_owned_post(self.db, account, post, instant)
            row.data = {**row.data, "publication_id": publication.id}
            evid_rows = (
                await self.db.scalars(
                    select(SourceEvidence).where(
                        SourceEvidence.platform == "instagram",
                        SourceEvidence.lane == "own",
                        SourceEvidence.external_id == media_id,
                    )
                )
            ).all()
            evidence = next((row for row in evid_rows if row.user_id == self.user_id), None)
            if evidence is None and evid_rows:
                evidence = evid_rows[0]
                evidence.user_id = self.user_id
            for orphan in evid_rows:
                if evidence is None or orphan.id == evidence.id:
                    continue
                await self.db.delete(orphan)
            data = {
                **(evidence.data if evidence else {}),
                "account_id": account.id,
                "provider_user_id": account.ig_user_id,
                "caption": text,
                "source_url": post.get("permalink"),
                "published_at": published.isoformat(),
                "availability": "active",
                "format": fmt,
                "caption_features": caption_features(text),
                "caption_reextract_required": False,
                "content_completeness": previous.get("content_completeness", "metadata_only"),
                "metrics": {
                    "likes_count": post.get("like_count"),
                    "comments_count": post.get("comments_count"),
                },
                "acquisition": "meta",
                "verification": "owner_authorized_listing",
                "qualification": "observed_sample_not_proven_pattern",
                "eligible_for": "identity_context",
            }
            if evidence and evidence.data.get("provider_user_id") not in {None, account.ig_user_id}:
                raise AppError(
                    "ACCOUNT_CONTEXT_CHANGED", "Source belongs to another provider account", 409
                )
            if evidence:
                evidence.user_id = self.user_id
                evidence.data, evidence.observed_at, evidence.eligible = data, instant, True
            else:
                self.db.add(
                    SourceEvidence(
                        user_id=self.user_id,
                        platform="instagram",
                        lane="own",
                        external_id=media_id,
                        format=fmt,
                        data=data,
                        eligible=True,
                        observed_at=instant,
                    )
                )
            if selected and row.data["analysis_state"] == "pending":
                admission_rows.append(row)
        if weekly and complete:
            seen = {str(p["id"]) for p, _ in timed}
            for row in rows:
                if (
                    aware(row.published_at) >= instant - timedelta(days=30)
                    and row.media_id not in seen
                    and row.data.get("availability") != "removed"
                ):
                    row.data = {
                        **row.data,
                        "availability": "removed",
                        "removed_at": instant.isoformat(),
                    }
                    removed.append(row.media_id)
                    await self.set_availability(account, row.media_id, False)
        max_time = max([t for _, t in timed], default=None)
        next_high = max([aware(datetime.fromisoformat(high))] if high else [], default=None)
        if complete and max_time and (not next_high or max_time > next_high):
            next_high = max_time
        state.data = {
            **state.data,
            "connection_status": "connected",
            "reason": None,
            "sync_deferred_reason": None,
            "automatic_discovery": state.data.get("automatic_discovery", True),
            "consecutive_failures": 0,
            "connection_revision": connection_revision,
            "bootstrapped_at": state.data.get("bootstrapped_at") or instant.isoformat(),
            "last_sync": instant.isoformat(),
            "high_water": next_high.isoformat() if next_high else high,
            "last_reconciliation": instant.isoformat()
            if weekly and complete
            else state.data.get("last_reconciliation"),
            "complete_overlap": complete,
            "overlap_hours": 72,
            "scan_limit": 1000,
            "new_ids": new,
            "changed_ids": changed,
            "restored_ids": restored,
            "removed_ids": removed,
            "new_posts": len(new),
            "changed_captions": len(changed),
            "restored_posts": len(restored),
            "removed_posts": len(removed),
            "metadata_observed": len(timed),
            "analysis_limit": owner_limit,
            "metadata_overflow": max(
                0, len(unseen if not first else timed) - owner_limit
            ),
            "content_changed_at": instant.isoformat()
            if new or changed or removed or restored
            else state.data.get("content_changed_at"),
        }
        await self.capture_baselines(
            account, state, list(lookup.values()), instant, baseline_complete
        )
        proof = await self.db.scalar(
            select(Capability).where(
                Capability.user_id == self.user_id,
                Capability.platform == "instagram",
                Capability.name == "media",
            )
        )
        if not proof:
            proof = Capability(user_id=self.user_id, platform="instagram", name="media")
            self.db.add(proof)
        proof.status, proof.data = (
            "proven",
            {
                "account_id": account.id,
                "provider_user_id": account.ig_user_id,
                "route": "owner_media_listing",
                "observed_at": instant.isoformat(),
                "items": len(native),
            },
        )
        if any(
            finite_nonnegative(p.get("like_count")) or finite_nonnegative(p.get("comments_count"))
            for p in native
        ):
            metric_proof = await self.db.scalar(
                select(Capability).where(
                    Capability.user_id == self.user_id,
                    Capability.platform == "instagram",
                    Capability.name == "metrics",
                )
            )
            if not metric_proof:
                metric_proof = Capability(
                    user_id=self.user_id, platform="instagram", name="metrics"
                )
                self.db.add(metric_proof)
            metric_proof.status = "proven"
            metric_proof.data = {
                **proof.data,
                "scope": "media_likes_and_comments_only",
                "unproven_metrics": ["views", "reach", "saves", "shares"],
            }
        await self.db.flush()
        from app.services.attribution import match

        for row in lookup.values():
            if row.media_id in new and row.data.get("publication_id"):
                matched = await match(self.db, self.user_id, row.data["publication_id"])
                publication = await self.db.get(Publication, row.data["publication_id"])
                row.data = {
                    **row.data,
                    "origin": publication.origin,
                    "matching_status": matched["status"],
                }
        if dispatch and self.redis:
            from app.services.queue import create_job

            for row in lookup.values():
                if row.media_id not in changed or row.data.get("admission") != "full_analysis":
                    continue
                caption_key = "caption-admission:" + fingerprint(
                    [row.id, row.data["caption_fingerprint"]]
                )
                if not await self.db.scalar(
                    select(EngineEvent.id).where(
                        EngineEvent.user_id == self.user_id, EngineEvent.event_key == caption_key
                    )
                ):
                    caption_job = await create_job(
                        self.db,
                        self.redis,
                        self.user_id,
                        "engine",
                        {
                            "action": "caption_extract",
                            "ingested_post_id": row.id,
                            "caption_fingerprint": row.data["caption_fingerprint"],
                            "ingestion_admission": True,
                        },
                        commit=False,
                    )
                    self.db.add(
                        EngineEvent(
                            user_id=self.user_id,
                            event_key=caption_key,
                            kind="caption_extraction_admission",
                            subject_id=row.id,
                            data={"job_id": caption_job.id},
                        )
                    )
                    row.data = {
                        **row.data,
                        "caption_extraction_job_id": caption_job.id,
                        "caption_extraction_state": "pending",
                    }

            to_admit = []
            for row in admission_rows:
                # Existing durable checkpoint makes replay free from duplicate jobs.
                key = "ingestion-admission:" + fingerprint([row.id, row.data["analysis_revision"]])
                existing = await self.db.scalar(
                    select(EngineEvent).where(
                        EngineEvent.user_id == self.user_id, EngineEvent.event_key == key
                    )
                )
                if not existing:
                    to_admit.append((row, key))
            if len(to_admit) == 1:
                row, key = to_admit[0]
                job = await create_job(
                    self.db,
                    self.redis,
                    self.user_id,
                    "engine",
                    {
                        "action": "ingest_content",
                        "ingested_post_id": row.id,
                        "ingestion_admission": True,
                    },
                    commit=False,
                )
                self.db.add(
                    EngineEvent(
                        user_id=self.user_id,
                        event_key=key,
                        kind="ingestion_admission",
                        subject_id=row.id,
                        data={"job_id": job.id, "revision": row.data["analysis_revision"]},
                    )
                )
                row.data = {**row.data, "analysis_job_id": job.id}
            elif len(to_admit) > 1:
                # One batch job instead of one ingest_content job per post:
                # each single-post job pays a full Apify actor run (~21 s)
                # plus an analysis LLM call (~13 s), serially behind the
                # per-user lock — 4 posts cost ~140 s on first bootstrap.
                # The batch makes one Apify call for all shortcodes and
                # analyses the posts in parallel (see analyze_posts); one
                # checkpoint EngineEvent per row keeps replay idempotent.
                job = await create_job(
                    self.db,
                    self.redis,
                    self.user_id,
                    "engine",
                    {
                        "action": "ingest_batch",
                        "ingested_post_ids": [str(row.id) for row, _ in to_admit],
                        "ingestion_admission": True,
                    },
                    commit=False,
                )
                for row, key in to_admit:
                    self.db.add(
                        EngineEvent(
                            user_id=self.user_id,
                            event_key=key,
                            kind="ingestion_admission",
                            subject_id=row.id,
                            data={"job_id": job.id, "revision": row.data["analysis_revision"]},
                        )
                    )
                    row.data = {**row.data, "analysis_job_id": job.id}
        await self.db.commit()
        return {
            "account_id": account.id,
            "provider_user_id": account.ig_user_id,
            "status": "connected",
            "data": state.data,
        }

    async def set_availability(self, account, media_id, active):
        evidence = await self.db.scalar(
            select(SourceEvidence).where(
                SourceEvidence.user_id == self.user_id,
                SourceEvidence.lane == "own",
                SourceEvidence.external_id == media_id,
            )
        )
        if evidence and evidence.data.get("provider_user_id") == account.ig_user_id:
            evidence.eligible = active
            evidence.data = {**evidence.data, "availability": "active" if active else "removed"}
        publication = await self.db.scalar(
            select(Publication).where(
                Publication.user_id == self.user_id, Publication.platform_post_id == media_id
            )
        )
        if publication and publication.data.get("provider_user_id") == account.ig_user_id:
            publication.data = {
                **publication.data,
                "availability": "active" if active else "removed",
            }

    async def capture_baselines(self, account, state, rows, instant, complete):
        window = [
            r
            for r in rows
            if aware(r.published_at) >= instant - timedelta(days=90)
            and r.data.get("availability") == "active"
        ]
        metrics = {}
        for fmt in ["reel", "carousel", "static"]:
            subset = [r for r in window if r.format == fmt]
            metrics[fmt] = {
                "posts": len(subset),
                "likes_count_median": median(
                    [
                        r.data["native"]["like_count"]
                        for r in subset
                        if finite_nonnegative(r.data.get("native", {}).get("like_count"))
                    ]
                )
                if any(
                    finite_nonnegative(r.data.get("native", {}).get("like_count")) for r in subset
                )
                else None,
            }
        fixed = state.data.get("pre_connection_baseline")
        snapshot = {
            "captured_at": instant.isoformat(),
            "window_days": 90,
            "account_id": account.id,
            "provider_user_id": account.ig_user_id,
            "source_ids": [r.media_id for r in window],
            "metrics": metrics,
            "complete": complete,
            "metric_age_basis": "current_lifetime_counters_not_d7",
            "followers": account.profile.get("followers_count"),
            "followers_status": "observed_current_profile",
            "provenance": "meta",
        }
        if fixed is None:
            fixed = snapshot
            state.data = {
                **state.data,
                "pre_connection_baseline": fixed,
                "first_8_week_reference": fixed,
            }
        elapsed = (
            instant - aware(datetime.fromisoformat(fixed["captured_at"]))
        ).total_seconds() / 86400
        current, initial = snapshot.get("followers"), fixed.get("followers")
        growth = {
            "followers_per_day": (current - initial) / elapsed
            if elapsed >= 1 and finite_nonnegative(current) and finite_nonnegative(initial)
            else None,
            "elapsed_days": elapsed,
            "post_attributed_follows": None,
            "basis": "observed_account_stock_change",
        }
        state.data = {**state.data, "rolling_baseline": snapshot, "growth_rate_reference": growth}
        for kind, value in [
            ("pre_connection", fixed),
            ("rolling", snapshot),
            ("growth_rate", growth),
            ("first_8_weeks", fixed),
        ]:
            key = "baseline:" + fingerprint([account.id, account.ig_user_id, kind, value])
            if not await self.db.scalar(
                select(EngineEvent.id).where(
                    EngineEvent.user_id == self.user_id, EngineEvent.event_key == key
                )
            ):
                self.db.add(
                    EngineEvent(
                        user_id=self.user_id,
                        event_key=key,
                        kind="account_baseline",
                        subject_id=account.id,
                        data={
                            "kind": kind,
                            "provider_user_id": account.ig_user_id,
                            "snapshot": value,
                        },
                    )
                )

    async def analyze_post(self, post_id):
        row = await owned(self.db, IngestedPost, post_id, self.user_id)
        account = await self.account()
        if (row.account_id, row.provider_user_id) != (account.id, account.ig_user_id):
            raise AppError(
                "ACCOUNT_CONTEXT_CHANGED", "Analysis belongs to a previous connection", 409
            )
        return await self._analyze_loaded_row(row, account)

    async def _analyze_loaded_row(self, row, account, prefetched=None):
        """Analyse one already-loaded post. ``prefetched`` is an optional
        {shortcode: ReelNormalized} map from a batch Apify call; when it is
        given, no per-post Apify call is made. Everything else is identical
        to the old analyze_post body — including the native_speech fallback
        when a reel has no transcript."""
        if row.data.get("availability") != "active":
            return {"status": "removed", "post_id": row.id}
        from app.services.understanding import admission

        decision = admission(row)
        if decision["tier"] == "metadata":
            return {"status": "metadata_only", "post_id": row.id, "admission": decision}
        if row.data.get("analysis_state") == "complete":
            return {"status": "already_analyzed", "post_id": row.id}
        native = row.data["native"]
        # A row analysed before the revision field existed carries no
        # revision; stamp the current one so the stored result can be
        # matched to the pipeline that produced it. Without this, the
        # migration endpoint can never tell an analysed post from an
        # unanalysed one and re-queues it on every migration.
        revision = row.data.get("analysis_revision") or REVISION
        if row.format == "reel":
            match = re.search(
                r"instagram\.com/(?:reel|p)/([A-Za-z0-9_-]+)", native.get("permalink", "")
            )
            if not match:
                return await self.store_analysis(
                    row,
                    {"status": "metadata_only", "reason": "no_permitted_reel_locator"},
                    revision,
                )
            code = match.group(1)
            from app.services.apify import ApifyService

            if prefetched is not None:
                # Batch path: the transcript already came from the single
                # Apify call in analyze_posts; never pay a second actor run.
                fetched = [prefetched[code]] if code in prefetched else []
            else:
                try:
                    fetched = await ApifyService(
                        self.db, self.user_id, self.redis, run_id=self.run_id
                    ).get_reel_transcripts([code])
                except ScrapeError:
                    fetched = []
            reel = next((r for r in fetched if r.shortcode == code), None)
            speech_provenance = {}
            if not reel or not reel.transcript:
                from app.schemas.normalized import ReelNormalized
                from app.services.native_speech import native_speech

                try:
                    text, speech_provenance = await native_speech(
                        self.db, self.user_id, self.run_id, row.data["publication_id"]
                    )
                    reel = (
                        reel.model_copy(update={"transcript": text})
                        if reel
                        else ReelNormalized(
                            shortcode=code,
                            url=native["permalink"],
                            transcript=text,
                            caption=native.get("caption") or "",
                            timestamp=row.published_at,
                            likes_count=native.get("like_count"),
                            comments_count=native.get("comments_count"),
                        )
                    )
                except AppError as exc:
                    return await self.store_analysis(
                        row,
                        {
                            "status": "metadata_only",
                            "reason": exc.code,
                            "speech_available": False,
                            "visual_video_understanding": False,
                        },
                        revision,
                    )
            from app.models.entities import AuditRun
            from app.services.pipeline import Pipeline

            run = await owned(self.db, AuditRun, self.run_id, self.user_id)
            payload = reel.model_dump(mode="json")
            if speech_provenance:
                payload["speech_provenance"] = speech_provenance
            payload.update(account_id=account.id, provider_user_id=account.ig_user_id)
            existing = await self.db.scalar(
                select(Reel).where(Reel.user_id == self.user_id, Reel.shortcode == code)
            )
            if existing:
                existing.data = payload
            else:
                self.db.add(
                    Reel(user_id=self.user_id, shortcode=code, owner_type="self", data=payload)
                )
            analysis = await Pipeline(self.db, self.redis, run).analyze({"reels": [payload]})
            result = {
                "status": "complete",
                "modality": "transcript_only",
                "reel": payload,
                "analysis": analysis.model_dump(mode="json"),
            }
            evidence = await self.db.scalar(
                select(SourceEvidence).where(
                    SourceEvidence.user_id == self.user_id,
                    SourceEvidence.lane == "own",
                    SourceEvidence.external_id == row.media_id,
                )
            )
            if evidence:
                evidence.data = {
                    **evidence.data,
                    "transcript": reel.transcript,
                    "content_completeness": "transcript_only",
                }
        else:
            from app.services.native_visual import review_native

            result = await review_native(
                self.db, self.user_id, self.run_id, row.data["publication_id"]
            )
            result = {
                **result,
                "status": "complete"
                if result.get("learning_eligible") is True
                or result.get("status") == "complete_supplied_sequence"
                and not result.get("unavailable")
                else "metadata_only",
            }
        return await self.store_analysis(row, result, revision)

    async def analyze_posts(self, post_ids):
        """Analyse several own posts in one batch job (action ingest_batch).

        First bootstrap paid one full Apify actor run (~21 s) plus one
        analysis LLM call (~13 s) per post, serially behind the per-user
        lock — 4 posts cost ~140 s before SUGGEST could even start. The
        batch makes ONE Apify call for all reel shortcodes, then analyses
        the posts in parallel with asyncio.gather, each post on its own DB
        session (one AsyncSession must never be shared across concurrent
        tasks — same rule as the Daily 3 v2 lanes). The per-post work is
        the same _analyze_loaded_row the single-post path uses, so a batch
        post is analysed exactly as it would be on its own.
        """
        from app.db.session import Session

        # Ids pass through untouched: single-post jobs carry row.id as-is
        # and the batch context carries the same values as strings; the
        # column type differs between Postgres (UUID) and the sqlite test
        # harness (string), and owned() compares correctly either way only
        # when the value is not coerced here.
        ids = list(post_ids)
        account = await self.account()
        # Triage on the main session: which posts still need work, and
        # which reel shortcodes the single Apify call must cover. The
        # per-post helper re-checks everything in its own session, so
        # this is only a shortcut for the transcript fetch.

        todo = []
        codes = []
        results = []
        for post_id in ids:
            row = await owned(self.db, IngestedPost, post_id, self.user_id)
            if (row.account_id, row.provider_user_id) != (account.id, account.ig_user_id):
                raise AppError(
                    "ACCOUNT_CONTEXT_CHANGED", "Analysis belongs to a previous connection", 409
                )
            if row.data.get("analysis_state") == "complete":
                results.append({"post_id": str(post_id), "status": "already_analyzed"})
                continue
            todo.append(row)
            if row.format == "reel":
                native = row.data.get("native") or {}
                match = re.search(
                    r"instagram\.com/(?:reel|p)/([A-Za-z0-9_-]+)",
                    native.get("permalink", ""),
                )
                if match:
                    codes.append(match.group(1))
        prefetched = {}
        if codes:
            from app.services.apify import ApifyService

            try:
                fetched = await ApifyService(
                    self.db, self.user_id, self.redis, run_id=self.run_id
                ).get_reel_transcripts(codes)
            except ScrapeError:
                fetched = []
            prefetched = {item.shortcode: item for item in fetched}

        async def _one(row):
            async with Session() as lane_db:
                service = IngestionService(lane_db, self.user_id, self.redis, self.run_id)
                lane_row = await owned(lane_db, IngestedPost, row.id, self.user_id)
                lane_account = await service.account()
                if (lane_row.account_id, lane_row.provider_user_id) != (
                    lane_account.id,
                    lane_account.ig_user_id,
                ):
                    raise AppError(
                        "ACCOUNT_CONTEXT_CHANGED",
                        "Analysis belongs to a previous connection",
                        409,
                    )
                try:
                    out = await service._analyze_loaded_row(lane_row, lane_account, prefetched)
                except Exception as exc:
                    # One post failing must not fail the batch: discard any
                    # partial writes from this lane, record the failure the
                    # way the run_step failure handler does for a
                    # single-post job, then continue with the others.
                    code = exc.code if isinstance(exc, AppError) else "STEP_FAILED"
                    await lane_db.rollback()
                    lane_row = await owned(lane_db, IngestedPost, row.id, self.user_id)
                    lane_row.data = {
                        **lane_row.data,
                        "analysis_state": "failed",
                        "analysis_error": code,
                    }
                    await lane_db.commit()
                    return {"post_id": str(row.id), "status": "failed", "error": code}
                return {**out, "post_id": str(out.get("post_id", row.id))}

        # Bounded fan-out: unbounded per-post sessions exhausted the DB pool
        # on large batches (multi-day slowdown contributor).
        _sem = asyncio.Semaphore(4)

        async def _bounded(row):
            async with _sem:
                return await _one(row)

        outcomes = await asyncio.gather(*[_bounded(row) for row in todo]) if todo else []
        results.extend(outcomes)
        failed = [entry for entry in outcomes if entry.get("status") == "failed"]
        if todo and len(failed) == len(outcomes):
            # Every post that needed work failed: report failure honestly
            # instead of completing with nothing analysed.
            raise AppError(
                "INGEST_BATCH_FAILED", "Every post in the batch failed analysis", 502
            )
        return {
            "status": "partial" if failed else "complete",
            "posts": results,
        }

    async def analysis_context(self):
        account = await self.account()
        posts = [p for p in await self.posts(account) if p.data.get("availability") == "active"]
        completed = [p for p in posts if p.data.get("analysis_state") == "complete"]
        results = [
            deepcopy(p.data.get("analysis_result", {}))
            for p in completed
            if not p.data.get("caption_analysis_stale")
        ]
        reel_results = [r for r in results if r.get("reel") and r.get("analysis")]
        aggregate: dict = {
            key: [item for result in reel_results for item in result["analysis"].get(key, [])]
            for key in [
                "reel_breakdowns",
                "themes",
                "hook_patterns",
                "formats",
                "strengths",
                "weaknesses",
                "recommendations",
            ]
        }
        for breakdown in aggregate["reel_breakdowns"]:
            breakdown["rank_in_sample"] = None
        languages = {r["analysis"].get("detected_language", "unknown") for r in reel_results}
        aggregate.update(
            detected_language=next(iter(languages))
            if len(languages) == 1
            else "mixed"
            if languages
            else "unknown",
            limitations=[
                "Independent per-post observations; no cross-post performance ranking or visual video understanding."
            ],
        )
        return {
            "reels": [r["reel"] for r in reel_results],
            "analysis": aggregate,
            "counts": {
                "observed": len(posts),
                "complete": len(completed),
                "pending": sum(p.data.get("analysis_state") == "pending" for p in posts),
                "metadata_only": sum(
                    p.data.get("analysis_state") == "metadata_only" for p in posts
                ),
                "failed": sum(p.data.get("analysis_state") == "failed" for p in posts),
            },
            "account_id": account.id,
            "provider_user_id": account.ig_user_id,
        }

    async def extract_caption(self, post_id, expected=None):
        from app.schemas.ingestion import CaptionFacts
        from app.services.llm import LLMClient

        row = await owned(self.db, IngestedPost, post_id, self.user_id)
        account = await self.account()
        if (row.account_id, row.provider_user_id) != (account.id, account.ig_user_id):
            raise AppError("ACCOUNT_CONTEXT_CHANGED", "Caption belongs to another identity", 409)
        if row.data.get("availability") != "active":
            return {"status": "removed"}
        source = {"caption": row.data["native"].get("caption") or ""}
        digest = fingerprint(source["caption"])
        if expected and digest != expected:
            return {"status": "superseded"}
        if row.data.get("caption_extraction_fingerprint") == digest:
            return {"status": "already_extracted", "post_id": row.id}
        result = await LLMClient(self.db, self.user_id, self.run_id).generate(
            "caption_extract", source, CaptionFacts
        )
        result = CaptionFacts.model_validate(result.model_dump(), context={"source": source})
        facts = result.model_dump(mode="json")
        row.data = {
            **row.data,
            "caption_extraction": facts,
            "caption_extraction_fingerprint": digest,
            "caption_extraction_state": "complete",
        }
        evidence = await self.db.scalar(
            select(SourceEvidence).where(
                SourceEvidence.user_id == self.user_id,
                SourceEvidence.external_id == row.media_id,
                SourceEvidence.lane == "own",
            )
        )
        if evidence and evidence.data.get("provider_user_id") == account.ig_user_id:
            evidence.data = {
                **evidence.data,
                "caption_extraction": facts,
                "caption_extraction_fingerprint": digest,
            }
        self.db.add(
            EngineEvent(
                user_id=self.user_id,
                event_key="caption-extraction:" + uid(),
                kind="caption_extracted",
                subject_id=row.id,
                data={
                    "caption_version": row.data["caption_version"],
                    "fingerprint": digest,
                    "facts": facts,
                    "provider_user_id": account.ig_user_id,
                    "video_reanalysis": False,
                },
            )
        )
        await self.db.commit()
        return {"status": "complete", "post_id": row.id, "video_reanalysis": False}

    async def store_analysis(self, row, result, revision):
        self.db.add(
            EngineEvent(
                user_id=self.user_id,
                event_key="post-analysis:" + uid(),
                kind="ingestion_analysis",
                subject_id=row.id,
                data={
                    "revision": revision,
                    "caption_version": row.data["caption_version"],
                    "result": result,
                    "provider_user_id": row.provider_user_id,
                },
            )
        )
        row.data = {
            **row.data,
            "analysis_state": result["status"],
            "analysis_revision": revision,
            "caption_analysis_stale": False,
            "analysis_result": result,
            "content_completeness": result.get("modality", result["status"]),
        }
        source = await self.db.scalar(
            select(SourceEvidence).where(
                SourceEvidence.user_id == self.user_id,
                SourceEvidence.lane == "own",
                SourceEvidence.external_id == row.media_id,
            )
        )
        if source and source.data.get("provider_user_id") == row.provider_user_id:
            source.data = {
                **source.data,
                "analysis_state": result["status"],
                "content_completeness": row.data["content_completeness"],
                "understanding_state": "pending"
                if row.format == "reel"
                else "complete_visual_scope"
                if result["status"] == "complete"
                else "unavailable",
            }
            if row.format != "reel" and result["status"] == "complete":
                frames = []
                for asset in result.get("assets", []):
                    facts = asset.get("facts", {})
                    frames.append(
                        {
                            "position": asset["position"],
                            "asset_key": asset["asset_key"],
                            "purpose": facts.get("inferred_purpose"),
                            "visible_cta": (facts.get("cta_text") or "")[:400],
                            "visible_text_excerpts": [
                                item["text"][:160] for item in facts.get("visible_text", [])[:3]
                            ],
                            "basis": "bounded_model_observation_excerpt_not_performance_proof",
                        }
                    )
                source.data = {
                    **source.data,
                    "understanding_observations": frames,
                    "eligible_for": "content_context_not_performance_proof",
                }
        await self.db.commit()
        if result["status"] == "complete" and row.format == "reel" and self.redis:
            from app.services.queue import create_job

            key = "understanding-admission:" + fingerprint(
                [row.id, revision, row.data["caption_version"]]
            )
            if not await self.db.scalar(
                select(EngineEvent.id).where(
                    EngineEvent.user_id == self.user_id, EngineEvent.event_key == key
                )
            ):
                job = await create_job(
                    self.db,
                    self.redis,
                    self.user_id,
                    "engine",
                    {
                        "action": "content_understanding",
                        "ingestion_admission": True,
                        "input": {"post_id": row.id, "allow_external_analysis": True},
                    },
                    commit=False,
                )
                self.db.add(
                    EngineEvent(
                        user_id=self.user_id,
                        kind="understanding_admission",
                        event_key=key,
                        subject_id=row.id,
                        data={"job_id": job.id},
                    )
                )
                row.data = {
                    **row.data,
                    "understanding_state": "pending",
                    "understanding_job_id": job.id,
                }
                await self.db.commit()
        return {"post_id": row.id, "status": result["status"], "revision": revision}
