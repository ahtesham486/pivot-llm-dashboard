import asyncio
import hashlib
import json
from datetime import datetime, timedelta
from decimal import Decimal
from time import perf_counter

import httpx
from apify_client import ApifyClientAsync
from apify_client.errors import ApifyApiError
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import ScrapeError
from app.models.entities import ScrapeCache, now
from app.schemas.normalized import (
    ProfileNormalized,
    ReelNormalized,
    normalize_collected_comment,
    normalize_profile,
    normalize_reel,
)

_SHARED_CLIENT = None


def _shared_apify_client(settings):
    # One client per process. Previously every ApifyService built a new
    # ApifyClientAsync and nothing ever closed it, leaking HTTP connections
    # and FDs across days of worker uptime.
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None:
        http_timeout = max(90, settings.apify_timeout_seconds + 60)
        _SHARED_CLIENT = ApifyClientAsync(
            token=settings.apify_token.get_secret_value(),
            max_retries=0,
            timeout_secs=http_timeout,
        )
    return _SHARED_CLIENT


async def close_shared_apify_client():
    global _SHARED_CLIENT
    client, _SHARED_CLIENT = _SHARED_CLIENT, None
    close = getattr(client, "aclose", None) or getattr(client, "close", None)
    if close is not None:
        result = close()
        if result is not None:
            await result


class ApifyService:
    def __init__(self, db, user_id, redis, client=None, run_id=None):
        self.db, self.user_id, self.redis = db, user_id, redis
        self.run_id = run_id
        self.settings = get_settings()
        self.creator_username: str | None = None
        # F077: provider-reported cost of last scrape (usageTotalUsd);
        # None when cached/unknown — never fabricated.
        self.last_scrape_cost_usd = None
        self.last_scrape_cost_basis = None
        self._injected_client = client is not None
        self.client = client or _shared_apify_client(self.settings)

    @property
    def enabled(self) -> bool:
        return self.settings.apify_effective

    async def read_with_retry(self, operation):
        for attempt in range(3):
            try:
                return await operation()
            except (httpx.TransportError, ApifyApiError) as exc:
                status = getattr(exc, "status_code", 503)
                if attempt == 2 or status not in {408, 429, 500, 502, 503, 504}:
                    raise
                await asyncio.sleep(2**attempt)

    async def scrape(self, actor, payload, kind, limit):
        from app.services.foundation_controls import require_processing, routed_models
        from app.services.foundation_events import usage_record

        await require_processing(self.db, self.user_id)
        if not self.settings.apify_effective and not self._injected_client:
            raise ScrapeError(
                "Apify is disabled or APIFY_TOKEN is not configured; "
                "falling back to official/metadata-only data",
                category="apify_disabled",
                retry_safe=False,
                source_path="official_or_metadata_only",
                coverage="metadata_only",
            )
        actors, route_version = await routed_models(self.db, "acquisition_" + kind, [actor])
        actor = actors[0]
        started = perf_counter()
        s = self.settings
        if limit < 1 or limit > (
            s.comment_collection_limit if kind == "comment" else s.apify_max_results
        ):
            raise ScrapeError("Requested scrape exceeds configured result limit")
        key = hashlib.sha256(json.dumps([actor, payload], sort_keys=True).encode()).hexdigest()
        # Per-user cache avoids cross-tenant retention/deletion conflicts.
        async with self.redis.lock(
            f"scrape:{self.user_id}:{key}", timeout=s.apify_timeout_seconds + 90, blocking_timeout=5
        ):
            cached = await self.db.scalar(
                select(ScrapeCache).where(
                    ScrapeCache.user_id == self.user_id,
                    ScrapeCache.cache_key == key,
                    ScrapeCache.expires_at > now(),
                )
            )
            if cached:
                self.last_scrape_cost_usd = None
                self.last_scrape_cost_basis = "cache_hit_no_provider_run"
                return cached.data
            from app.models.engine import EngineEvent

            checkpoint_key = f"apify-acquisition:{key}"
            checkpoint = await self.db.scalar(
                select(EngineEvent).where(
                    EngineEvent.user_id == self.user_id,
                    EngineEvent.event_key == checkpoint_key,
                )
            )
            if (
                checkpoint
                and checkpoint.data.get("status") in {"starting", "uncertain"}
                and not checkpoint.data.get("run_id")
            ):
                raise ScrapeError(
                    "A prior actor start has no confirmed result; reconcile it before starting again",
                    retry_safe=False,
                    category="start_uncertain",
                )
            run = None
            if checkpoint and checkpoint.data.get("run_id"):
                from app.services.engine_policy import aware

                expires = checkpoint.data.get("expires_at")
                if not expires or aware(datetime.fromisoformat(expires)) > now():
                    run = {"id": checkpoint.data["run_id"]}
            if checkpoint is None:
                checkpoint = EngineEvent(
                    user_id=self.user_id,
                    event_key=checkpoint_key,
                    kind="acquisition_checkpoint",
                    data={},
                )
                self.db.add(checkpoint)
            try:
                # Do not retry an ambiguous actor start: it may already be billable.
                if run is None:
                    checkpoint.data = {
                        "status": "starting",
                        "actor": actor,
                        "cache_key": key,
                        "expires_at": (
                            now() + timedelta(seconds=s.scrape_cache_ttl_seconds)
                        ).isoformat(),
                    }
                    await self.db.commit()
                    run = await self.client.actor(actor).start(
                        run_input=payload,
                        memory_mbytes=s.apify_memory_mb,
                        timeout_secs=s.apify_timeout_seconds,
                        max_items=limit,
                        max_total_charge_usd=Decimal(str(s.apify_max_charge_usd)),
                    )
                    checkpoint.data = {**checkpoint.data, "status": "accepted", "run_id": run["id"]}
                    _accepted = await self.db.scalar(
                        select(EngineEvent).where(
                            EngineEvent.user_id == self.user_id,
                            EngineEvent.event_key == f"apify-run:{run['id']}",
                        )
                    )
                    if _accepted is None:
                        self.db.add(
                            EngineEvent(
                                user_id=self.user_id,
                                event_key=f"apify-run:{run['id']}",
                                kind="provider_run_accepted",
                                subject_id=run["id"],
                                data={"actor": actor, "cache_key": key},
                            )
                        )
                    await self.db.commit()
                completed = await asyncio.wait_for(
                    self.read_with_retry(
                        lambda: self.client.run(run["id"]).wait_for_finish(
                            wait_secs=s.apify_timeout_seconds
                        )
                    ),
                    timeout=s.apify_timeout_seconds + 10,
                )
                if not completed or completed["status"] != "SUCCEEDED":
                    raise ScrapeError("Scrape did not complete within its time or cost budget")
                items = await self.read_with_retry(
                    lambda: self.client.dataset(completed["defaultDatasetId"]).list_items(
                        limit=limit
                    )
                )
                normalizer = normalize_profile if kind == "profile" else normalize_reel
                if kind == "comment":
                    from app.services.comments import CommentService

                    identity = CommentService(self.db, self.user_id).pseudonym

                    def normalize_comment(item):
                        return normalize_collected_comment(
                            item, identity, getattr(self, "creator_username", None)
                        )

                    normalizer = normalize_comment
                normalized = []
                finished = completed.get("finishedAt")
                captured_at = (
                    datetime.fromisoformat(finished.replace("Z", "+00:00"))
                    if isinstance(finished, str)
                    else finished
                    if isinstance(finished, datetime)
                    else now()
                )
                for item in items.items[:limit]:
                    try:
                        normalized.append(
                            {
                                **normalizer(item).model_dump(mode="json"),
                                "_acquired_at": captured_at.isoformat(),
                            }
                        )
                    except Exception:
                        # Skip malformed actor rows instead of failing the whole influencer.
                        continue
                if kind == "reel":
                    max_duration = s.max_reel_duration_seconds
                    normalized = [
                        item
                        for item in normalized
                        if item.get("duration") is None
                        or float(item["duration"]) <= max_duration
                    ]
                if kind == "profile" and any(p.get("is_private") for p in normalized):
                    raise ScrapeError("Only public Instagram profiles can be analyzed")
                if kind == "reel" and not normalized:
                    raise ScrapeError("No public reels were returned for this account")
                if kind == "profile" and not normalized:
                    raise ScrapeError("Public profile was not found")
            except asyncio.CancelledError:
                if run:
                    await self.client.run(run["id"]).abort()
                raise
            except Exception as exc:
                failure_key = (
                    f"acquisition-failure:{run['id']}" if run else f"acquisition-failure:{key}"
                )
                existing_usage = await self.db.scalar(
                    select(EngineEvent.id).where(
                        EngineEvent.user_id == self.user_id,
                        EngineEvent.event_key == "usage:" + failure_key,
                    )
                )
                if not existing_usage:
                    usage_record(
                        self.db,
                        self.user_id,
                        failure_key,
                        "acquisition",
                        actor=actor,
                        success=False,
                        route_version=route_version,
                        run_id=self.run_id,
                        latency_ms=round((perf_counter() - started) * 1000, 3),
                    )
                    await self.db.commit()
                status = getattr(exc, "status_code", None)
                if run is None:
                    checkpoint.data = {
                        **checkpoint.data,
                        "status": "rejected" if status and 400 <= status < 500 else "uncertain",
                    }
                    await self.db.commit()
                if isinstance(exc, ScrapeError):
                    raise
                provider_status = getattr(exc, "status_code", None)
                provider_message = str(getattr(exc, "message", "") or "")
                credential = s.apify_token.get_secret_value()
                if credential:
                    provider_message = provider_message.replace(credential, "[redacted]")
                category = (
                    "provider_rejected" if provider_status else "transport_or_response_failure"
                )
                raise ScrapeError(
                    "Apify request failed; inspect provider availability, account limits and actor permissions",
                    provider_status=provider_status,
                    provider_error_type=getattr(exc, "type", None),
                    provider_message=provider_message[:300]
                    if isinstance(exc, ApifyApiError)
                    else None,
                    category=category,
                    retry_safe=bool(run)
                    and (not provider_status or provider_status in {408, 429, 500, 502, 503, 504}),
                    actor_id=actor,
                ) from None
            old = await self.db.scalar(
                select(ScrapeCache).where(
                    ScrapeCache.user_id == self.user_id, ScrapeCache.cache_key == key
                )
            )
            usage_key = "acquisition:" + run["id"]
            already_logged = await self.db.scalar(
                select(EngineEvent.id).where(
                    EngineEvent.user_id == self.user_id,
                    EngineEvent.event_key == "usage:" + usage_key,
                )
            )
            if not already_logged:
                usage_record(
                    self.db,
                    self.user_id,
                    usage_key,
                    "acquisition",
                    cost=completed.get("usageTotalUsd"),
                    actor=actor,
                    provider_run_id=run["id"],
                    route_version=route_version,
                    run_id=self.run_id,
                    items=len(normalized),
                    success=True,
                    latency_ms=round((perf_counter() - started) * 1000, 3),
                )
                if kind == "comment":
                    usage_record(
                        self.db,
                        self.user_id,
                        "comments:" + run["id"],
                        "comments",
                        items=len(normalized),
                        success=True,
                        cost_basis="included_in_acquisition",
                    )
            checkpoint.data = {
                **checkpoint.data,
                "status": "completed",
                "dataset_id": completed["defaultDatasetId"],
                "completed_at": now().isoformat(),
                "normalized_items": len(normalized),
            }
            if old:
                old.data, old.expires_at = (
                    normalized,
                    now() + timedelta(seconds=s.scrape_cache_ttl_seconds),
                )
            else:
                self.db.add(
                    ScrapeCache(
                        user_id=self.user_id,
                        cache_key=key,
                        data=normalized,
                        expires_at=now() + timedelta(seconds=s.scrape_cache_ttl_seconds),
                    )
                )
            self.last_scrape_cost_usd = completed.get("usageTotalUsd")
            self.last_scrape_cost_basis = (
                "provider_reported_usage_total_usd"
                if self.last_scrape_cost_usd is not None
                else "provider_did_not_report_cost"
            )
            await self.db.commit()
            return normalized

    async def get_profile(self, username):
        data = await self.scrape(
            self.settings.apify_profile_actor,
            {
                "directUrls": [f"https://www.instagram.com/{username}/"],
                "resultsType": "details",
                "resultsLimit": 1,
            },
            "profile",
            1,
        )
        if not data or not data[0]["username"]:
            raise ScrapeError("Public profile was not found")
        return ProfileNormalized.model_validate(data[0])

    async def get_recent_reels(self, username, limit=10, *, with_transcripts: bool | None = None):
        include_transcript = (
            self.settings.apify_include_transcript if with_transcripts is None else with_transcripts
        )
        # Fetch lightweight metadata first. Transcript extraction is a paid
        # per-audio-minute add-on, so it must only run after duration filtering.
        payload = {
            "username": [username],
            "resultsLimit": limit,
            "skipPinnedPosts": True,
            "includeTranscript": False,
            "includeDownloadedVideo": self.settings.apify_include_downloaded_video,
        }
        if self.settings.apify_include_shares_count:
            payload["includeSharesCount"] = True
        data = await self.scrape(
            self.settings.apify_reel_actor,
            payload,
            "reel",
            limit,
        )
        data = [
            item
            for item in data
            if item.get("duration") is None
            or float(item["duration"]) <= self.settings.max_reel_duration_seconds
        ]
        if include_transcript and data:
            transcript_rows = await self._transcript_rows(
                [item["shortcode"] for item in data if item.get("shortcode")]
            )
            transcripts = {item.shortcode: item.transcript for item in transcript_rows}
            data = [
                {**item, "transcript": transcripts.get(item.get("shortcode"))}
                for item in data
            ]
        reels = [
            ReelNormalized.model_validate(item)
            for item in data
            if item.get("duration") is None
            or float(item["duration"]) <= self.settings.max_reel_duration_seconds
        ]
        return sorted(
            reels, key=lambda r: r.timestamp.timestamp() if r.timestamp else 0, reverse=True
        )[:limit]

    async def _transcript_rows(self, shortcodes_or_urls):
        if not shortcodes_or_urls:
            return []
        urls = [
            value
            if value.startswith("https://www.instagram.com/reel/")
            else f"https://www.instagram.com/reel/{value}/"
            for value in shortcodes_or_urls
        ]
        data = await self.scrape(
            self.settings.apify_reel_actor,
            {
                "username": urls,
                "resultsLimit": len(urls),
                "includeTranscript": self.settings.apify_include_transcript,
                "includeDownloadedVideo": self.settings.apify_include_downloaded_video,
            },
            "reel",
            len(urls),
        )
        return [
            ReelNormalized.model_validate(item)
            for item in data
            if item.get("duration") is None
            or float(item["duration"]) <= self.settings.max_reel_duration_seconds
        ]

    async def get_reel_transcripts(self, shortcodes_or_urls):
        """Fetch transcripts only after a non-billable duration preflight."""
        if not shortcodes_or_urls:
            return []
        urls = [
            value
            if value.startswith("https://www.instagram.com/reel/")
            else f"https://www.instagram.com/reel/{value}/"
            for value in shortcodes_or_urls
        ]
        metadata = await self.scrape(
            self.settings.apify_reel_actor,
            {
                "username": urls,
                "resultsLimit": len(urls),
                "includeTranscript": False,
                "includeDownloadedVideo": self.settings.apify_include_downloaded_video,
            },
            "reel",
            len(urls),
        )
        eligible = [item["shortcode"] for item in metadata if item.get("shortcode")]
        return await self._transcript_rows(eligible)

    async def search(self, niche):
        # Profile search requires an authorized Instagram session. Hashtag/tag
        # pages are deliberately not used because they are not leaders.
        tag = str(niche or "content").strip().lstrip("#").replace(" ", "")
        raw_cookies = self.settings.apify_instagram_session_cookies.get_secret_value()
        if not raw_cookies:
            raise ScrapeError("No shared leader catalogue or authenticated discovery session configured")
        try:
            cookies = json.loads(raw_cookies)
        except json.JSONDecodeError as exc:
            raise ScrapeError("APIFY_INSTAGRAM_SESSION_COOKIES must be valid JSON") from exc
        return await self.scrape(
            self.settings.apify_profile_actor,
            {
                "search": tag,
                "searchType": "user",
                "sessionCookies": cookies,
                "searchLimit": 15,
                "resultsType": "details",
                "resultsLimit": 15,
            },
            "profile",
            15,
        )
