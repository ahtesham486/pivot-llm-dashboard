import asyncio
import json
from datetime import UTC, datetime, timedelta, timezone

import structlog
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError, ScrapeError
from app.core.security import cipher
from app.models.entities import (
    AuditResult,
    AuditRun,
    ContentIdea,
    Influencer,
    InstagramAccount,
    PerformanceSnapshot,
    ProfileSnapshot,
    Questionnaire,
    Reel,
    User,
    now,
)
from app.schemas.audit import (
    Analysis,
    Audit,
    ContentIdeasBundle,
    DeepDive,
)
from app.schemas.normalized import normalize_profile
from app.services.apify import ApifyService
from app.services.instagram import InstagramService
from app.services.leaders import select_leader_handles, selected_leaders
from app.services.llm import LLMClient
from app.services.metrics import metrics, profile_metrics

# One public-reel existence check may take this long per handle. A single
# metadata-only reel fetch (limit=1, no transcript) took ~10-30 s live
# (Dec 4, 2026: parallel checks resolved within ~33 s wall), so 40 s
# bounds a stalled actor run with headroom for a healthy slow check. A
# timeout leaves the handle unverified (kept), never dropped.
SUGGEST_REEL_CHECK_TIMEOUT_SECONDS = 40

# scrape() raises (never returns []) when zero reels survive — including
# when the duration filter removes them all — so this exact message is
# the "empty" signal. Anything else is a genuine failure.
_NO_PUBLIC_REELS_MESSAGE = "No public reels were returned for this account"

# Reel-check outcomes are cached per handle for 24 h, so repeat suggests
# skip the Apify call entirely. Public-reel existence is public
# information, so the key is global per handle, not per user. A cached
# false still drops the handle; it expires after 24 h, so a handle that
# gains public reels is re-checked the next day at the latest.
SUGGEST_REEL_CHECK_CACHE_TTL_SECONDS = 24 * 3600


def _reel_check_cache_key(handle):
    return f"suggest:reel-check:{handle.lower()}"


def _check_failure_reason(exc, timeout_seconds):
    """Short failure reason for an unverified handle: exception type plus
    one short message line, never a traceback."""
    if isinstance(exc, TimeoutError):
        return f"TimeoutError: no result within {timeout_seconds}s"
    message = str(exc).strip().splitlines()[0][:120] if str(exc).strip() else ""
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


async def filter_handles_with_public_reels(check, handles, *, timeout_seconds=40):
    """Split handles into (kept, dropped, unverified, unverified_reasons) by
    public-reel check.

    check(handle) returns the handle's public reels (empty list = none).
    Checks run in parallel and are individually bounded. A check that
    raises or times out leaves the handle unverified — kept, not dropped,
    because an Apify outage must not empty suggest; only a clean
    zero-reel result drops a handle. Nothing is invented: a kept handle
    proved it has at least one public reel. unverified_reasons maps each
    unverified handle to its failure reason, so the next live run tells
    us WHY a check failed instead of guessing.
    """
    results = await asyncio.gather(
        *(
            asyncio.wait_for(check(handle), timeout=timeout_seconds)
            for handle in handles
        ),
        return_exceptions=True,
    )
    kept, dropped, unverified = [], [], []
    unverified_reasons = {}
    for handle, outcome in zip(handles, results):
        if isinstance(outcome, BaseException):
            unverified.append(handle)
            unverified_reasons[handle] = _check_failure_reason(outcome, timeout_seconds)
        elif outcome:
            kept.append(handle)
        else:
            dropped.append(handle)
    return kept, dropped, unverified, unverified_reasons


class Pipeline:
    def __init__(self, db, redis, run, on_progress=None):
        self.db, self.redis, self.run = db, redis, run
        self.s = get_settings()
        self.scraper = ApifyService(db, run.user_id, redis, run_id=run.id)
        self.llm = LLMClient(db, run.user_id, run.id)
        # Optional async callable (progress, stage) reported by the ENGINE
        # step's daily() at real sub-steps. Other steps ignore it.
        self.on_progress = on_progress
        # Handles retried after a no-reels ScrapeError during this
        # suggest run, for the suggest_reel_check log line. Built
        # lazily in _reel_check too: tests construct Pipeline via
        # object.__new__ and bypass this __init__.
        self._reel_check_retried: list[str] = []

    async def save_reels(self, reels, owner_type, leader_username=None):
        identity = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.run.user_id)
        )
        for reel in reels:
            payload = reel.model_dump(mode="json") if hasattr(reel, "model_dump") else dict(reel)
            if identity:
                payload.update(account_id=identity.id, provider_user_id=identity.ig_user_id)
            if leader_username:
                payload["leader_username"] = leader_username
            shortcode = payload["shortcode"]
            existing = await self.db.scalar(
                select(Reel).where(Reel.user_id == self.run.user_id, Reel.shortcode == shortcode)
            )
            if existing:
                # Never wipe a stored transcript with a later null/empty scrape.
                prior = existing.data or {}
                if prior.get("transcript") and not payload.get("transcript"):
                    payload = {**payload, "transcript": prior["transcript"]}
                existing.data = payload
                existing.owner_type = "self" if existing.owner_type == "self" else owner_type
            else:
                self.db.add(
                    Reel(
                        user_id=self.run.user_id,
                        shortcode=shortcode,
                        owner_type=owner_type,
                        data=payload,
                    )
                )
        await self.db.commit()

    def _reuse_cutoff(self):
        return now() - timedelta(days=self.s.analysis_reuse_days)

    def _reuse_window_label(self) -> str:
        days = self.s.analysis_reuse_days
        return f"last {days} day" + ("" if days == 1 else "s")

    def _is_fresh(self, ts: datetime | None) -> bool:
        if ts is None:
            return False
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        return ts >= self._reuse_cutoff()

    async def _prior_context(
        self, step: str, *, prefer_kinds: list[str] | None = None
    ) -> dict | None:
        if step == "REELS_ANALYSIS":
            from app.services.ingestion import IngestionService

            account = await self.db.scalar(
                select(InstagramAccount).where(InstagramAccount.user_id == self.run.user_id)
            )
            if account:
                context = await IngestionService(self.db, self.run.user_id).analysis_context()
                if context["counts"]["observed"]:
                    return context if context["reels"] else None
        # Same-run earlier steps are always available (audit pipeline wiring).
        if self.run.context.get(step):
            return self.run.context[step]
        if bool(self.run.context.get("force_refresh")):
            return None
        cutoff = self._reuse_cutoff()
        rows = (
            await self.db.scalars(
                select(AuditRun)
                .where(
                    AuditRun.user_id == self.run.user_id,
                    AuditRun.id != self.run.id,
                    AuditRun.status == "completed",
                    AuditRun.updated_at >= cutoff,
                )
                .order_by(AuditRun.updated_at.desc())
                .limit(40)
            )
        ).all()
        preferred = prefer_kinds or []
        active_handles = (
            {
                row.username
                for row in (await self.db.scalars(selected_leaders(self.run.user_id))).all()
            }
            if step == "INFLUENCERS"
            else None
        )
        candidates: list[tuple[int, dict]] = []
        identity = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.run.user_id)
        )
        for row in rows:
            scope = (row.context or {}).get("foundation_snapshot", {})
            if identity and (scope.get("account_id"), scope.get("provider_user_id")) != (
                identity.id,
                identity.ig_user_id,
            ):
                continue
            payload = (row.context or {}).get(step)
            if not payload:
                continue
            if active_handles is not None:
                payload_handles = {
                    (item.get("profile") or {}).get("username")
                    for item in payload.get("influencers", [])
                }
                if payload_handles != active_handles:
                    continue
            rank = 0
            if preferred and row.kind in preferred:
                rank += 100
            if step == "REELS_ANALYSIS":
                reels = payload.get("reels") or []
                with_tx = sum(1 for r in reels if r.get("transcript"))
                rank += with_tx * 2 + len(reels)
            candidates.append((rank, payload))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    async def _reels_from_db(self, owner_type: str, *, fresh_only: bool = True) -> list[dict]:
        rows = (
            await self.db.scalars(
                select(Reel).where(Reel.user_id == self.run.user_id, Reel.owner_type == owner_type)
            )
        ).all()
        cutoff = self._reuse_cutoff() if fresh_only else None
        selections = (
            (
                await self.db.scalars(
                    select(Influencer).where(Influencer.user_id == self.run.user_id)
                )
            ).all()
            if owner_type == "influencer"
            else []
        )
        explicit_selection = any("_pivot_active" in row.profile for row in selections)
        active_handles = {
            row.username for row in selections if row.profile.get("_pivot_active", True)
        }
        reels = []
        identity = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.run.user_id)
        )
        for row in rows:
            if identity and (row.data.get("account_id"), row.data.get("provider_user_id")) != (
                identity.id,
                identity.ig_user_id,
            ):
                continue
            if explicit_selection and row.data.get("leader_username") not in active_handles:
                continue
            if not row.data:
                continue
            acquired = (
                datetime.fromisoformat(row.data["acquired_at"])
                if row.data.get("acquired_at")
                else row.created_at
            )
            if cutoff is not None and not self._is_fresh(acquired):
                continue
            reels.append(dict(row.data))
        reels.sort(key=lambda r: r.get("timestamp") or "", reverse=True)
        return reels

    async def _merge_stored_transcripts(self, reels: list[dict]) -> list[dict]:
        if not reels:
            return reels
        codes = [r["shortcode"] for r in reels if r.get("shortcode")]
        rows = (
            await self.db.scalars(
                select(Reel).where(Reel.user_id == self.run.user_id, Reel.shortcode.in_(codes))
            )
        ).all()
        by_code = {
            row.shortcode: (row.data or {}).get("transcript")
            for row in rows
            if (row.data or {}).get("transcript")
        }
        return [
            {**r, "transcript": r.get("transcript") or by_code.get(r.get("shortcode"))}
            for r in reels
        ]

    async def execute(self, step):
        from app.services.entitlements import require_feature

        action = self.run.context.get("action", "")
        feature = (
            "planner"
            if action.startswith("planner_")
            else "pre_post"
            if action in {"pre_post", "pre_post_upload"}
            else "daily3"
            if action == "daily3"
            else "brand_outreach"
            if action.startswith("brand_")
            else "creator"
        )
        await require_feature(self.db, self.run.user_id, feature)
        return await getattr(self, step.lower())()

    async def analyze(self, data):
        from app.services.analysis_validation import lock_analysis
        from app.services.learning import learning_state, recommendation_context

        data = {
            **data,
            "qualified_pattern_context": recommendation_context(
                await learning_state(self.db, self.run.user_id)
            ),
        }

        reels = data.get("reels") or []
        if len(reels) > 10:
            # Bound response size. Each accessible Reel is interpreted once;
            # aggregated findings remain observations, not qualified learning.
            analyses = []
            for offset in range(0, len(reels), 10):
                part = {**data, "reels": reels[offset : offset + 10]}
                analyses.append(
                    lock_analysis(await self.llm.generate("analysis", part, Analysis), part)
                )
            merged = analyses[0].model_dump()
            merged["reel_breakdowns"] = [
                item.model_dump() for analysis in analyses for item in analysis.reel_breakdowns
            ]
            for field in [
                "themes",
                "hook_patterns",
                "formats",
                "strengths",
                "weaknesses",
                "recommendations",
            ]:
                unique = {}
                for analysis in analyses:
                    for item in getattr(analysis, field):
                        unique[(item.text, tuple(item.evidence))] = item.model_dump()
                merged[field] = list(unique.values())
            merged["limitations"] = list(
                dict.fromkeys(note for analysis in analyses for note in analysis.limitations)
            )
            languages = {a.detected_language for a in analyses if a.detected_language != "unknown"}
            merged["detected_language"] = (
                next(iter(languages))
                if len(languages) == 1
                else "mixed"
                if languages
                else "unknown"
            )
            return lock_analysis(Analysis.model_validate(merged), data)
        return lock_analysis(await self.llm.generate("analysis", data, Analysis), data)

    async def _store_profile_snapshot(self, result: dict):
        snapshot = await self.db.scalar(
            select(ProfileSnapshot).where(ProfileSnapshot.run_id == self.run.id)
        )
        if snapshot:
            snapshot.data = result
        else:
            self.db.add(ProfileSnapshot(user_id=self.run.user_id, run_id=self.run.id, data=result))
        await self.db.commit()

    async def profile(self):
        account = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.run.user_id)
        )
        if not account:
            raise AppError("IG_DISCONNECTED", "Instagram account is disconnected", 422)
        prior = await self._prior_context("PROFILE", prefer_kinds=["profile", "reels", "audit"])
        if prior and prior.get("profile"):
            await self._store_profile_snapshot(prior)
            return prior, [
                f"Reused profile analysis from the {self._reuse_window_label()}; "
                "skipped Graph/Apify refresh."
            ]
        # Initial ingestion just fetched this authorized native profile. Reuse
        # that observation briefly instead of fetching Graph and Apify again.
        cached = account.profile or {}
        observed = None
        try:
            observed = datetime.fromisoformat(cached.get("_observed_at", ""))
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            pass
        fresh = bool(
            not self.run.context.get("force_refresh")
            and observed
            and timedelta(0) <= now() - observed < timedelta(minutes=5)
            and str(cached.get("user_id")) == str(account.ig_user_id)
            and cached.get("username") == account.username
        )
        raw = cached if fresh else await InstagramService().profile(
            cipher().decrypt(account.encrypted_token.encode()).decode()
        )
        profile = normalize_profile(raw)
        warnings = []
        if not fresh:
            try:
                extra = await self.scraper.get_profile(account.username)
                profile = profile.model_copy(update={"external_url": extra.external_url})
            except ScrapeError:
                warnings.append("Profile enrichment unavailable; Graph API profile used.")
        result = {"profile": profile.model_dump(mode="json"), "metrics": profile_metrics(profile)}
        if not fresh:
            account.profile = {**account.profile, **raw, "_observed_at": now().isoformat()}
        from app.models.engine import EngineEvent
        from app.services.operations import finite_nonnegative

        followers = raw.get("followers_count")
        existing_counter = await self.db.scalar(
            select(EngineEvent.id).where(
                EngineEvent.user_id == self.run.user_id,
                EngineEvent.event_key == f"native-followers:{self.run.id}",
            )
        )
        if finite_nonnegative(followers) and not existing_counter:
            stamp = observed if fresh else now()
            self.db.add(
                EngineEvent(
                    user_id=self.run.user_id,
                    event_key=f"native-followers:{self.run.id}",
                    kind="native_follower_observation",
                    subject_id=account.id,
                    data={
                        "value": followers,
                        "observed_at": stamp.isoformat(),
                        "account_id": account.id,
                        "provider_user_id": account.ig_user_id,
                        "provenance": "meta",
                        "scope": "account_follower_stock_not_post_follows",
                    },
                )
            )
        await self._store_profile_snapshot(result)
        return result, warnings

    def _transcript_of(self, reel) -> str | None:
        if hasattr(reel, "transcript") and not isinstance(reel, dict):
            return reel.transcript
        return (reel or {}).get("transcript") if isinstance(reel, dict) else None

    def _transcript_warnings(self, reels, label: str) -> list[str]:
        if not reels:
            return []
        missing = sum(1 for r in reels if not self._transcript_of(r))
        if missing == 0:
            return []
        if missing == len(reels):
            return [
                f"{label}: Apify returned no transcripts for {missing}/{len(reels)} reels; "
                "analysis used captions only. Confirm APIFY_INCLUDE_TRANSCRIPT=true and Apify billing."
            ]
        return [
            f"{label}: transcripts missing for {missing}/{len(reels)} reels; those were caption-only."
        ]

    async def reels_analysis(self):
        profile = self.run.context["PROFILE"]["profile"]
        warnings: list[str] = []
        force = bool(self.run.context.get("force_refresh"))
        if not force:
            prior = await self._prior_context("REELS_ANALYSIS", prefer_kinds=["reels", "audit"])
            if prior and prior.get("reels"):
                reels = await self._merge_stored_transcripts(list(prior["reels"]))
                data = {**prior, "reels": reels}
                await self.save_reels(reels, "self")
                warnings.append(
                    f"Reused reels analysis from the {self._reuse_window_label()}; "
                    "skipped Apify re-scrape and repeat reel LLM."
                )
                warnings.extend(self._transcript_warnings(reels, "Creator reels"))
                if not data.get("analysis") and reels:
                    data["analysis"] = (await self.analyze(data)).model_dump()
                return data, warnings

        reels = await self.scraper.get_recent_reels(
            profile["username"],
            self.run.context.get("limit", self.s.max_owner_content),
            with_transcripts=True,
        )
        await self.save_reels(reels, "self")
        computed = metrics(reels, profile.get("followers"))
        data = {"reels": [r.model_dump(mode="json") for r in reels], "metrics": computed}
        warnings = self._transcript_warnings(reels, "Creator reels")
        if not reels:
            warnings.append("No recent public reels found.")
        else:
            data["analysis"] = (await self.analyze(data)).model_dump()
        return data, warnings

    async def influencers(self):
        query = selected_leaders(self.run.user_id)
        if self.run.context.get("influencer_id"):
            query = query.where(Influencer.id == self.run.context["influencer_id"])
        influencers = (await self.db.scalars(query.limit(self.s.max_influencers))).all()
        result, warnings, failures = [], [], []
        needed = {item.username for item in influencers}
        force = bool(self.run.context.get("force_refresh"))
        if not force and needed:
            prior = await self._prior_context("INFLUENCERS", prefer_kinds=["influencer", "audit"])
            prior_rows = (prior or {}).get("influencers") or []
            by_user = {
                (row.get("profile") or {}).get("username"): row
                for row in prior_rows
                if (row.get("profile") or {}).get("username")
            }
            if needed.issubset(by_user):
                for username in needed:
                    row = dict(by_user[username])
                    row["reels"] = await self._merge_stored_transcripts(
                        list(row.get("reels") or [])
                    )
                    await self.save_reels(row["reels"], "influencer", username)
                    warnings.extend(self._transcript_warnings(row["reels"], f"@{username}"))
                    result.append(row)
                data = {
                    "influencers": result,
                    "creator": self.run.context.get("REELS_ANALYSIS", {}),
                }
                warnings.insert(
                    0,
                    f"Reused influencer analysis from the {self._reuse_window_label()}; "
                    "skipped Apify re-scrape.",
                )
                if result and not (prior or {}).get("comparison"):
                    data["comparison"] = (await self.analyze(data)).model_dump()
                elif prior and prior.get("comparison"):
                    data["comparison"] = prior["comparison"]
                return data, warnings

        async def _scrape_one(item):
            # Apify cache writes use this pipeline's AsyncSession. Never share it
            # across concurrent tasks; provider-only concurrency belongs in adapters.
            profile = await self.scraper.get_profile(item.username)
            reels = await self.scraper.get_recent_reels(
                item.username,
                min(
                    self.s.apify_max_results,
                    max(self.s.max_reels_per_influencer * 3, self.s.max_reels_per_influencer),
                ),
                with_transcripts=True,
            )
            # Pinned items are profile decoration, not representative recent
            # leader content. Providers may expose either normalized or raw
            # pin flags; exclude both forms before the configured limit is
            # consumed.
            reels = [
                reel
                for reel in reels
                if not bool(
                    getattr(reel, "is_pinned", False)
                    or getattr(reel, "isPinned", False)
                    or (isinstance(reel, dict) and (reel.get("is_pinned") or reel.get("isPinned")))
                )
            ][: self.s.max_reels_per_influencer]
            return item.username, profile, reels

        # Scrape each saved influencer concurrently (profile + reels in parallel).
        scraped = []
        for item in influencers:
            try:
                scraped.append(await _scrape_one(item))
            except Exception as exc:
                scraped.append(exc)
        for item, outcome in zip(influencers, scraped):
            if isinstance(outcome, Exception):
                failures.append(
                    {
                        "influencer_id": item.id,
                        "error": outcome.code
                        if isinstance(outcome, AppError)
                        else "PROVIDER_FAILURE",
                        "details": outcome.details if isinstance(outcome, AppError) else {},
                    }
                )
                message = outcome.message if isinstance(outcome, ScrapeError) else "scrape failed"
                warnings.append(f"Influencer @{item.username} unavailable; skipped. ({message})")
                continue
            username, profile, reels = outcome
            await self.save_reels(reels, "influencer", username)
            warnings.extend(self._transcript_warnings(reels, f"@{username}"))
            result.append(
                {
                    "profile": profile.model_dump(),
                    "reels": [r.model_dump(mode="json") for r in reels],
                    "metrics": metrics(reels, profile.followers),
                }
            )
        data = {
            "influencers": result,
            "creator": self.run.context.get("REELS_ANALYSIS", {}),
            "failures": failures,
        }
        if not influencers:
            warnings.append("No saved influencers to analyze.")
        elif not result:
            message = "Could not scrape reels for any saved influencer. Check Apify token/limits and retry."
            if self.run.kind == "influencer":
                raise AppError("INFLUENCER_SCRAPE_FAILED", message, 502, warnings=warnings)
            warnings.append(message)
        if result:
            data["comparison"] = (await self.analyze(data)).model_dump()
        return data, warnings

    async def deep_dive(self):
        warnings: list[str] = []
        had_reels_in_run = bool((self.run.context or {}).get("REELS_ANALYSIS"))
        prior_reels = await self._prior_context("REELS_ANALYSIS", prefer_kinds=["reels", "audit"])
        if prior_reels and prior_reels.get("reels"):
            own = list(prior_reels["reels"])
            self.run.context = {**self.run.context, "REELS_ANALYSIS": prior_reels}
            if not had_reels_in_run:
                warnings.append(
                    f"Reused reels analysis from the {self._reuse_window_label()}; "
                    "skipped full re-scrape of the creator feed."
                )
        else:
            own = await self._reels_from_db("self", fresh_only=True)
            if own:
                warnings.append(
                    f"Reused saved creator reels from the {self._reuse_window_label()}; "
                    "skipped full reels analysis scrape."
                )
            else:
                raise AppError(
                    "PREREQUISITES_MISSING",
                    f"Run POST /analysis/reels first (or within the last "
                    f"{self.s.analysis_reuse_days} days); deep-dive reuses that data.",
                    422,
                    missing=["reels"],
                )

        own = await self._merge_stored_transcripts(own)
        selected = self.run.context.get("reel_shortcodes", [])
        if selected:
            if not set(selected).issubset({r["shortcode"] for r in own}):
                raise AppError(
                    "INVALID_REELS", "Choose shortcodes from the creator's recent reels", 422
                )
            own = [r for r in own if r["shortcode"] in selected]
        own = own[: self.run.context.get("count", self.s.deep_dive_count)]

        prior_influencers = await self._prior_context(
            "INFLUENCERS", prefer_kinds=["influencer", "audit"]
        )
        if prior_influencers:
            self.run.context = {**self.run.context, "INFLUENCERS": prior_influencers}
        others = []
        for influencer in (prior_influencers or {}).get("influencers", []):
            candidates = influencer.get("reels", [])
            candidates = sorted(
                candidates,
                key=lambda r: (
                    (
                        r.get("play_count")
                        if r.get("play_count") is not None
                        else r.get("view_count")
                    )
                    or 0
                ),
                reverse=True,
            )
            others.extend(candidates[:2])
        if not others:
            influencer_reels = await self._reels_from_db("influencer", fresh_only=True)
            others = influencer_reels[:2]
        others = await self._merge_stored_transcripts(others)

        inputs = own + others
        missing = [r["shortcode"] for r in inputs if not r.get("transcript")]
        transcripts: dict[str, str] = {}
        if missing:
            try:
                enriched = await self.scraper.get_reel_transcripts(missing)
                transcripts = {r.shortcode: r.transcript for r in enriched if r.transcript}
                if transcripts:
                    warnings.append(
                        f"Fetched transcripts for {len(transcripts)}/{len(missing)} reels still missing speech text."
                    )
                elif missing:
                    warnings.append(
                        f"Caption-only for {len(missing)} reel(s): Apify returned no speech transcript "
                        "(common for music/text overlays). Analysis continues from captions."
                    )
            except ScrapeError as exc:
                warnings.append(
                    f"Caption-only deep dive; transcript provider unavailable. ({exc.message})"
                )
        inputs = [
            {**r, "transcript": transcripts.get(r["shortcode"]) or r.get("transcript")}
            for r in inputs
        ]
        own_codes = {r["shortcode"] for r in own}

        def _persistable(reel: dict) -> dict:
            # Keep already-normalized dicts; only fill url if a prior row omitted it.
            if reel.get("url") or not reel.get("shortcode"):
                return reel
            return {
                **reel,
                "url": f"https://www.instagram.com/reel/{reel['shortcode']}/",
            }

        await self.save_reels(
            [_persistable(r) for r in inputs if r["shortcode"] in own_codes],
            "self",
        )
        await self.save_reels(
            [_persistable(r) for r in inputs if r["shortcode"] not in own_codes],
            "influencer",
        )

        # Reuse prior deep-dive LLM output for the same shortcodes — no repeat spend.
        target_codes = [r["shortcode"] for r in inputs]
        prior_dive = await self._prior_context("DEEP_DIVE", prefer_kinds=["deep_dive", "audit"])
        prior_items = {
            item.get("shortcode"): item
            for item in ((prior_dive or {}).get("analysis") or {}).get("reels", [])
            if item.get("shortcode")
        }
        reused = [prior_items[code] for code in target_codes if code in prior_items]
        need_llm = [r for r in inputs if r["shortcode"] not in prior_items]
        if reused and not need_llm:
            warnings.append(
                f"Reused deep dive from the {self._reuse_window_label()} for "
                f"{len(reused)} reel(s); skipped repeat LLM analysis."
            )
            limitations = list(((prior_dive or {}).get("analysis") or {}).get("limitations") or [])
            if any(not r.get("transcript") for r in inputs):
                limitations = list(
                    dict.fromkeys(
                        [
                            *limitations,
                            "Some reels remain caption-only; timing claims are hypotheses.",
                        ]
                    )
                )
            return {
                "analysis": {"reels": reused, "limitations": limitations},
                "reels": inputs,
            }, warnings

        llm_inputs = need_llm if reused else inputs
        result = await self.llm.generate("deep_dive", {"reels": llm_inputs}, DeepDive)
        merged_items = reused + result.reels
        # Keep creator order first, then influencer extras.
        by_code = {
            item.shortcode if hasattr(item, "shortcode") else item["shortcode"]: item
            for item in merged_items
        }
        ordered = []
        for code in target_codes:
            item = by_code.get(code)
            if item is None:
                continue
            ordered.append(item.model_dump() if hasattr(item, "model_dump") else item)
        limitations = list(result.limitations)
        if reused:
            warnings.append(
                f"Reused deep dive for {len(reused)} reel(s); analyzed {len(need_llm)} new reel(s)."
            )
            prior_limits = ((prior_dive or {}).get("analysis") or {}).get("limitations") or []
            limitations = list(dict.fromkeys([*prior_limits, *limitations]))
        if any(not r.get("transcript") for r in inputs):
            limitations = list(
                dict.fromkeys(
                    [
                        *limitations,
                        "Some reels remain caption-only; timing claims are hypotheses.",
                    ]
                )
            )
        return {
            "analysis": {"reels": ordered, "limitations": limitations},
            "reels": inputs,
        }, warnings

    async def questionnaire(self):
        item = await self.db.scalar(
            select(Questionnaire).where(Questionnaire.user_id == self.run.user_id)
        )
        if not item:
            return None, []
        return item.data, []

    async def audit_generation(self):
        from app.services.memory import MemoryService

        existing = await self.db.scalar(
            select(AuditResult).where(AuditResult.run_id == self.run.id)
        )
        if existing:
            return existing.data, []
        memory = await MemoryService(self.db, self.run.user_id, self.llm).retrieve(
            self.run.context.get("QUESTIONNAIRE", {}).get("niche", "content")
        )
        result = await self.llm.generate("audit", self.run.context, Audit, memory)
        data = result.model_dump(mode="json", by_alias=True)
        await self.ensure_active()
        self.db.add(AuditResult(user_id=self.run.user_id, run_id=self.run.id, data=data))
        for index, idea in enumerate(data["content_ideas"]):
            self.db.add(
                ContentIdea(user_id=self.run.user_id, run_id=self.run.id, position=index, data=idea)
            )
        self.db.add(
            PerformanceSnapshot(
                user_id=self.run.user_id,
                run_id=self.run.id,
                data=self.run.context["REELS_ANALYSIS"]["metrics"],
            )
        )
        await self.db.commit()
        return data, []

    async def ensure_active(self):
        await self.db.refresh(self.run, attribute_names=["status"], with_for_update=True)
        if self.run.status == "cancelled":
            raise AppError("CANCELLED", "Run cancelled", 409)

    async def memory_update(self):
        from app.services.memory import MemoryService

        service = MemoryService(self.db, self.run.user_id, self.llm)
        await service.update(self.run.context, self.run.context.get("source", self.run.id))
        await service.link_performance(self.run.context.get("REELS_ANALYSIS", {}).get("reels", []))
        return {"updated": True}, []

    async def influencer_add(self):
        username = self.run.context["username"]
        existing = await self.db.scalar(
            select(Influencer).where(
                Influencer.user_id == self.run.user_id, Influencer.username == username
            )
        )
        if existing:
            return {"id": existing.id, "username": username, "profile": existing.profile}, []
        await self.db.scalar(select(User).where(User.id == self.run.user_id).with_for_update())
        count = len((await self.db.scalars(selected_leaders(self.run.user_id))).all())
        if count >= self.s.max_influencers:
            raise AppError("INFLUENCER_LIMIT", "Maximum saved influencers reached", 422)
        await self.db.commit()
        profile = await self.scraper.get_profile(username)
        item = Influencer(user_id=self.run.user_id, username=username, profile=profile.model_dump())
        self.db.add(item)
        await self.db.commit()
        return {"id": item.id, "username": username, "profile": item.profile}, []

    async def influencer_select(self):
        result = await select_leader_handles(
            self.db, self.run.user_id, self.run.context["usernames"], self.scraper, self.run.id
        )
        # Persist a stable continuation: the creator may leave setup while selection runs.
        from app.services.queue import create_job

        previous_key = self.db.info.get("request_idempotency_key")
        self.db.info["request_idempotency_key"] = f"leader-bootstrap:{self.run.id}"
        try:
            analysis = await create_job(
                self.db, self.redis, self.run.user_id, "engine", {"action": "bootstrap"}
            )
        finally:
            if previous_key is None:
                self.db.info.pop("request_idempotency_key", None)
            else:
                self.db.info["request_idempotency_key"] = previous_key
        return {**result, "analysis_job_id": analysis.id}, []

    async def _fetch_reels_once(self, handle):
        from app.db.session import Session

        async with Session() as check_db:
            scraper = ApifyService(
                check_db, self.run.user_id, self.redis, run_id=self.run.id
            )
            return await scraper.get_recent_reels(handle, 5, with_transcripts=False)

    async def _reel_check(self, handle):
        # One ApifyService per handle on its own DB session: the job's
        # AsyncSession must never be shared across concurrent tasks (same
        # rule as the Daily 3 v2 lanes and the v6 batch ingest). Metadata
        # only — limit=5, no transcript, so this is the cheapest reliable
        # existence check for >=1 public reel: with limit=1 a single
        # over-duration reel emptied the result. The reel actor is the
        # only way: the profile actor is a full actor run too, and the
        # Instagram Graph API only covers the connected user's own
        # account, not arbitrary public handles.
        cache_key = _reel_check_cache_key(handle)
        try:
            cached = await self.redis.get(cache_key)
        except Exception:
            cached = None
        if cached is not None:
            try:
                entry = json.loads(cached)
            except (TypeError, ValueError):
                entry = None
            if isinstance(entry, dict) and isinstance(entry.get("has_reels"), bool):
                # The filter only reads truthiness (empty = no reels), so
                # a cached True is a one-element sentinel, never a reel.
                return [True] if entry["has_reels"] else []
        try:
            reels = await self._fetch_reels_once(handle)
        except ScrapeError as exc:
            # scrape() raises (never returns []) when zero reels survive,
            # including when the duration filter removes them all — so
            # before this fix the filter's drop path never fired live
            # (Dec 4 2026: dropped=0 in both the v7 and v8 runs) and
            # every no-reels handle was kept as "unverified". Retry once:
            # a transient Apify failure resolves on the second call,
            # while a genuinely empty account fails the same way twice.
            # Any other error still raises, so the filter marks it
            # unverified/kept instead of dropping it.
            if str(exc).strip() != _NO_PUBLIC_REELS_MESSAGE:
                raise
            retried = getattr(self, "_reel_check_retried", None)
            if retried is None:
                retried = self._reel_check_retried = []
            retried.append(handle)
            try:
                reels = await self._fetch_reels_once(handle)
            except ScrapeError as retry_exc:
                if str(retry_exc).strip() != _NO_PUBLIC_REELS_MESSAGE:
                    raise
                reels = []
        try:
            await self.redis.set(
                cache_key,
                json.dumps(
                    {
                        "has_reels": bool(reels),
                        "checked_at": datetime.now(UTC).isoformat(),
                    }
                ),
                ex=SUGGEST_REEL_CHECK_CACHE_TTL_SECONDS,
            )
        except Exception:
            pass
        return reels

    async def suggest(self):
        from app.schemas.audit import InfluencerSuggestions
        from app.services.influencer_discovery import (
            discovery_search_prompt,
            extract_instagram_handles,
            handle_from_instagram_url,
        )

        questionnaire, _ = await self.questionnaire()
        if not questionnaire:
            raise AppError("PREREQUISITES_MISSING", "Complete the questionnaire first", 422)
        # Discovery starts from OpenAI web search. No catalogue, session
        # search or Instagram HTTP requests on this endpoint — but every
        # candidate handle is verified below with one metadata-only Apify
        # reel fetch (limit=5, no transcript, no profile fetch), so only
        # influencers with public reels are ever shown. Live, Dec 4 2026:
        # daveramsey was suggested, selected, and then failed bootstrap
        # with SCRAPE_ERROR "No public reels were returned for this
        # account", and the leader card was built from synthetic
        # placeholder evidence instead.
        warnings: list[str] = []
        try:
            search = await self.llm.web_search(
                discovery_search_prompt(questionnaire, current_year=datetime.now(UTC).year)
            )
        except AppError as exc:
            structlog.get_logger().warning("openai_web_search_unavailable", code=exc.code)
            search = {"text": "", "urls": [], "citations": []}
            warnings.append("OPENAI_WEB_SEARCH_UNAVAILABLE")
        handles = extract_instagram_handles(search.get("text") or "", *list(search.get("urls") or []))
        cited = []
        for url in search.get("urls") or []:
            handle = handle_from_instagram_url(url)
            if handle and handle.lower() not in {h.lower() for h in cited}:
                cited.append(handle)
        ordered = cited + [h for h in handles if h.lower() not in {c.lower() for c in cited}]
        structlog.get_logger().info(
            "suggest_web_search_handles", run_id=self.run.id,
            handle_count=len(ordered), citation_count=len(search.get("urls") or []),
            text_chars=len(search.get("text") or ""),
        )
        # Keep existing candidate keys. Null means the search did not verify live
        # profile statistics/privacy; do not claim a profile scrape took place.
        # The reel check below is the only live verification on this endpoint.
        candidates = [
            {
                "username": handle, "name": handle, "biography": "",
                "external_url": f"https://www.instagram.com/{handle}/",
                "followers": None, "is_private": None, "source": "openai_web_search",
            }
            for handle in ordered[:6]
        ]
        discovery_mode = "openai_web_search"
        if not candidates:
            return {
                "candidates": [],
                "analysis": {
                    "suggestions": [],
                    "limitations": [
                        "No Instagram handles could be extracted from OpenAI web search sources. "
                        f"web_search returned {len(ordered)} candidate handle(s) "
                        f"from {len(search.get('urls') or [])} citation URL(s)."
                    ],
                },
            }, warnings + ["LEADER_DISCOVERY_UNAVAILABLE"]
        # Verify public reels BEFORE ranking, in parallel and bounded, so
        # the ranker never spends tokens on a handle whose content cannot
        # be scraped. A handle is dropped only on a clean zero-reel
        # result; a failed or timed-out check keeps it (unverified) so an
        # Apify outage does not empty suggest.
        kept, dropped, unverified, unverified_reasons = await filter_handles_with_public_reels(
            self._reel_check,
            [row["username"] for row in candidates],
            timeout_seconds=SUGGEST_REEL_CHECK_TIMEOUT_SECONDS,
        )
        structlog.get_logger().info(
            "suggest_reel_check", run_id=self.run.id,
            kept=len(kept), dropped=len(dropped), unverified=len(unverified),
            dropped_usernames=dropped, unverified_usernames=unverified,
            unverified_reasons=unverified_reasons,
            retried_after_no_reels=getattr(self, "_reel_check_retried", []),
        )
        if dropped and not kept and not unverified:
            return {
                "candidates": [],
                "analysis": {
                    "suggestions": [],
                    "limitations": [
                        "No suggested influencer has public reels — try again. "
                        f"Checked {len(dropped)} handle(s) and every one returned "
                        "zero public reels: " + ", ".join(f"@{h}" for h in dropped) + "."
                    ],
                },
            }, warnings + ["LEADER_NO_PUBLIC_REELS"]
        # A failed/timed-out reel check (ScrapeError, timeout) keeps the
        # handle as unverified with no warning: an Apify outage must not
        # empty suggest. Only a clean zero-reel result drops a handle
        # (handled above: all-dropped returns LEADER_NO_PUBLIC_REELS).
        allowed = {h.lower() for h in kept} | {h.lower() for h in unverified}
        candidates = [row for row in candidates if row["username"].lower() in allowed]
        # Rank only from the search discovery pool — never invent usernames.
        selected = await self.llm.generate(
            "suggest",
            {
                "candidates": candidates,
                "questionnaire": questionnaire,
                "current_year": datetime.now(timezone.utc).year,
                "discovery_mode": discovery_mode,
            },
            InfluencerSuggestions,
        )
        by_username = {row.get("username", "").lower(): row for row in candidates}
        suggestions = []
        for item in selected.suggestions:
            raw = by_username.get(item.username.lower(), {})
            if not raw:
                # Drop model picks that were not in the verified pool.
                continue
            suggestions.append({**raw, **item.model_dump()})
        if not suggestions:
            # Fallback: return source-backed search candidates if the ranker misfires.
            suggestions = [
                {
                    **row,
                    "reason": "Instagram handle found in OpenAI web search sources; live profile not verified.",
                    "relevance": 70,
                }
                for row in candidates[:3]
            ]
        return {
            "candidates": suggestions,
            "analysis": {
                "suggestions": [
                    {
                        "username": row["username"],
                        "name": row.get("name") or row["username"],
                        "reason": row.get("reason") or "",
                        "relevance": row.get("relevance", 70),
                    }
                    for row in suggestions
                ]
            },
        }, []

    async def regenerate(self):
        from app.schemas.engine import IterateInput
        from app.services.versions import VersionService

        service = VersionService(self.db, self.run.user_id)
        _, state = await service.state(self.run.context["idea_id"])
        result = await service.iterate(
            self.run.context["idea_id"],
            IterateInput(
                expected_version=state.current_version, instruction=self.run.context["instruction"]
            ),
            self.llm,
        )
        await self.db.commit()
        return result, []

    async def engine(self):
        from app.services.orchestrator import EngineOrchestrator

        return (
            await EngineOrchestrator(
                self.db, self.redis, self.run, on_progress=self.on_progress
            ).execute(),
            [],
        )

    async def recommendations(self):
        """Generate 3 full ready-to-shoot content ideas (POST /recommendations)."""
        from app.services.memory import MemoryService

        warnings: list[str] = []
        questionnaire, _ = await self.questionnaire()
        if not questionnaire:
            raise AppError(
                "PREREQUISITES_MISSING",
                "Complete the questionnaire before generating content ideas",
                422,
                missing=["questionnaire"],
            )
        profile = await self._prior_context("PROFILE", prefer_kinds=["profile", "reels", "audit"])
        reels = await self._prior_context("REELS_ANALYSIS", prefer_kinds=["reels", "audit"])
        if not reels or not reels.get("reels"):
            raise AppError(
                "PREREQUISITES_MISSING",
                f"Run POST /analysis/reels within the last {self.s.analysis_reuse_days} days "
                "before generating content ideas",
                422,
                missing=["reels"],
            )
        influencers = await self._prior_context("INFLUENCERS", prefer_kinds=["influencer", "audit"])
        deep_dive = await self._prior_context("DEEP_DIVE", prefer_kinds=["deep_dive", "audit"])
        if influencers:
            warnings.append(f"Using influencer analysis from the {self._reuse_window_label()}.")
        else:
            warnings.append(
                "No recent influencer analysis found; ideas use creator reels + memory only. "
                "Run influencer analyze for stronger pattern transfer."
            )
        if deep_dive:
            warnings.append(f"Using deep dive from the {self._reuse_window_label()}.")
        else:
            warnings.append(
                "No recent deep dive found; hook/pacing detail may be thinner. "
                "Run POST /deep-dive after reels for richer scripts."
            )

        recent_ideas = (
            await self.db.scalars(
                select(ContentIdea)
                .where(ContentIdea.user_id == self.run.user_id)
                .order_by(ContentIdea.created_at.desc())
                .limit(12)
            )
        ).all()
        question = self.run.context.get("question") or "Generate 3 ready-to-shoot reels"
        memory = await MemoryService(self.db, self.run.user_id, self.llm).retrieve(
            questionnaire.get("niche") or question
        )
        payload = {
            "question": question,
            "instruction": question,
            "PROFILE": profile or {},
            "REELS_ANALYSIS": reels,
            "INFLUENCERS": influencers or {},
            "DEEP_DIVE": deep_dive or {},
            "QUESTIONNAIRE": questionnaire,
            "recent_content_ideas": [row.data for row in recent_ideas],
        }
        result = await self.llm.generate("recommendations", payload, ContentIdeasBundle, memory)
        data = result.model_dump(mode="json")
        await self.ensure_active()
        saved = []
        for index, idea in enumerate(data["ideas"]):
            row = ContentIdea(
                user_id=self.run.user_id, run_id=self.run.id, position=index, data=idea
            )
            self.db.add(row)
            await self.db.flush()
            saved.append({"id": row.id, "position": index, "data": idea})
        await self.db.commit()
        return {
            "language": data["language"],
            "ideas": saved,
            "idea_ids": [item["id"] for item in saved],
            "limitations": data.get("limitations") or [],
        }, warnings
