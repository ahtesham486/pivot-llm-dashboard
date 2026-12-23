import asyncio
import logging
from datetime import timedelta
from time import monotonic

import structlog
from arq import cron
from arq.connections import RedisSettings
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.debug_logging import emit as debug_emit
from app.core.debug_logging import enabled as debug_enabled
from app.core.debug_logging import initial_job
from app.core.errors import AppError
from app.db.session import Session
from app.models.entities import AuditRun, InstagramAccount, LLMCall, ScrapeCache, now
from app.services.instagram import InstagramService
from app.services.ops_metrics import record_job_timing
from app.services.pipeline import Pipeline
from app.services.queue import KIND_STEPS, lock_key_for, recover_jobs, safe_dispatch


async def wake_next_job(redis, user_id, finished_run_id):
    """Wake fresh queued work after releasing the user lock; cron is a fallback."""
    async with Session() as db:
        pending = (
            await db.scalars(
                select(AuditRun)
                .where(
                    AuditRun.user_id == user_id,
                    AuditRun.status == "queued",
                    AuditRun.id != finished_run_id,
                )
                .order_by(AuditRun.created_at, AuditRun.id)
            )
        ).all()
        for candidate in pending:
            step = next(
                (name for name in KIND_STEPS.get(candidate.kind, [])
                 if candidate.steps.get(name, {}).get("status") != "completed"),
                None,
            )
            # Retry jobs already have their own deferred dispatch/backoff.
            if step and candidate.steps.get(step, {}).get("attempts", 0) == 0:
                await safe_dispatch(redis, candidate)
                return


async def _set_step_progress(run_id, step, progress, stage):
    """Write an intermediate progress value from a fresh session.

    The outer run_step session is busy inside Pipeline.execute(), so a
    separate short-lived session is the only safe way to surface
    progress while the step runs. Progress only moves forward, only
    while the step is still running, and the time-based watcher (see
    _run_pipeline_with_progress) never overwrites a real stage label.
    Progress is telemetry: any failure here is swallowed, never a
    reason to fail the step.
    """
    try:
        async with Session() as db:
            run = await db.get(AuditRun, run_id)
            if not run or run.status != "running":
                return
            state = dict((run.steps or {}).get(step) or {})
            if state.get("status") != "running":
                return
            current = state.get("progress", 0)
            if current > progress:
                return
            if current == progress and state.get("stage") == stage:
                return
            if stage == "working" and state.get("stage") not in (None, "claimed", "working"):
                return
            state.update(progress=max(current, progress), stage=stage)
            run.steps = {**run.steps, step: state}
            run.updated_at = now()
            await db.commit()
            structlog.get_logger().info(
                "job_progress",
                run_id=run_id,
                step=step,
                progress=state["progress"],
                stage=stage,
            )
    except Exception:
        pass


def _progress_reporter(run_id, step):
    """Async (progress, stage) callable handed to Pipeline/Orchestrator."""

    async def report(progress, stage):
        await _set_step_progress(run_id, step, progress, stage)

    return report


async def _run_pipeline_with_progress(db, redis, run, step):
    """Run Pipeline.execute(step) with real stage progress.

    The ENGINE step reports real sub-steps (evidence 25, candidates 50,
    each card 58/67/75) via on_progress. For steps with no stage hooks,
    a watcher advances 25 -> 40 -> 55 -> 70 every 10 s with stage
    "working" so the poller never sits at 10 for minutes; it stops the
    moment a real stage is reported. The 10 s interval is deliberate:
    recover_jobs re-dispatches rows whose updated_at is 30 s old, so a
    30 s watcher could not prove the step alive in time (Dec 4 Daily 3
    job 475dd9b1). The watcher is cancelled when the pipeline finishes,
    and the pipeline task is cancelled (and awaited) if the outer
    wait_for times out — it must not keep running LLM calls after the
    worker has moved on.
    """
    pipeline = Pipeline(db, redis, run, on_progress=_progress_reporter(run.id, step))

    async def _watch():
        pct = 10
        while not task.done():
            await asyncio.sleep(10)
            if task.done():
                break
            pct = min(70, pct + 15)
            await _set_step_progress(run.id, step, pct, "working")

    task = asyncio.create_task(pipeline.execute(step))
    watcher = asyncio.create_task(_watch())
    try:
        return await task
    except asyncio.CancelledError:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        raise
    finally:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass


async def run_step(ctx, run_id, step):
    started = monotonic()
    redis = ctx["redis"]
    async with Session() as db:
        run = await db.get(AuditRun, run_id)
        if not run or run.status in {"cancelled", "completed", "failed"}:
            return
        user_id = run.user_id
        # Whole-step lock (single-flight). The lock is held for the entire
        # step (TTL 1600 s, the arq job_timeout) and released only in the
        # finally below. The v1 code released it after the 30 s claim, so
        # a second run_step for the same step could claim it while the
        # first was still in LLM calls, reset progress to 10, and collide
        # on the same DB row — Dec 4 Daily 3 job 475dd9b1, attempts 2 and
        # 3 deadlocked on INSERT INTO engine_events. A duplicate now gets
        # job_lock_busy and returns; recover_jobs only re-dispatches
        # queued rows, so it is retried after this step finishes.
        # Trade-off, stated honestly: two same-user jobs cannot run LLM
        # work at the same time (previously they could, at the cost of
        # duplicate packs). daily() reads today's DailySet before
        # generating, so a duplicate pack is no longer possible either.
        # Exception: suggest runs use their own lock key (see
        # lock_key_for). Pipeline.suggest() reads only the questionnaire
        # and calls OpenAI web search — it never touches analysed posts
        # or account state — so waiting behind the ingest queue only
        # delayed the autosuggestion screen (Dec 4: ~2m51s for a 9 s
        # job) without protecting anything.
        lock = redis.lock(
            lock_key_for(run.kind, run.user_id, (run.context or {}).get("action")),
            timeout=1600,
            blocking_timeout=1,
        )
        claim_released = False
        if not await lock.acquire():
            # Always-on warning, not debug-gated: the Dec 4 logs only
            # showed this when API_DEBUG_LOGGING was on, so TINA could
            # not see why the second job was stuck.
            structlog.get_logger().warning(
                "job_lock_busy", run_id=run_id, kind=run.kind, step=step,
                status=run.status, reason="user_lock_busy",
            )
            if debug_enabled() and initial_job(run):
                debug_emit("job_debug_waiting", job_id=run_id, kind=run.kind, step=step,
                           status=run.status, reason="user_lock_busy")
            return  # Durable dispatcher retries the pending row.
        try:
            await db.refresh(run, with_for_update=True)
            if run.status in {"cancelled", "completed", "failed"}:
                return
            expected = KIND_STEPS.get(run.kind) or []
            steps = dict(run.steps or {})
            # Heal corrupted/empty step maps left by interrupted jobs.
            if expected and (not steps or any(name not in steps for name in expected)):
                healed = {
                    name: {
                        "status": "pending",
                        "progress": 0,
                        "attempts": 0,
                    }
                    for name in expected
                }
                for name, value in steps.items():
                    if name in healed and isinstance(value, dict):
                        healed[name] = value
                # Zombie "running" rows with an empty map cannot progress — fail them.
                if run.status == "running" and not steps:
                    run.status, run.updated_at = "failed", now()
                    run.steps = {
                        name: {
                            **healed[name],
                            "status": "failed",
                            "error": "CORRUPTED_STEPS",
                        }
                        for name in expected
                    }
                    await db.commit()
                    return
                run.steps = healed
                await db.commit()
                await db.refresh(run, with_for_update=True)
            pending = next(
                (
                    s
                    for s in KIND_STEPS[run.kind]
                    if run.steps.get(s, {}).get("status") != "completed"
                ),
                None,
            )
            if pending != step:
                return
            state = dict(run.steps[step])
            maximum_attempts = 3 + min(3, run.context.get("step_manual_retries", {}).get(step, 0))
            if state.get("attempts", 0) >= maximum_attempts:
                run.status, run.updated_at = "failed", now()
                run.steps = {
                    **run.steps,
                    step: {**state, "status": "failed", "error": "JOB_RETRY_LIMIT"},
                }
                await db.commit()
                return
            state.update(
                status="running", progress=10, stage="claimed",
                attempts=state.get("attempts", 0) + 1,
            )
            run.steps = {**run.steps, step: state}
            run.status, run.updated_at = "running", now()
            await db.commit()
            structlog.get_logger().info(
                "job_step_started", run_id=run_id, kind=run.kind, step=step,
                attempt=state["attempts"], progress=10, stage="claimed",
            )
            # The per-user lock is NOT released here: it is the
            # single-flight guard for the whole step (see above) and is
            # released only in the finally below.
            try:
                if debug_enabled() and initial_job(run):
                    debug_emit("job_debug_started", job_id=run_id, kind=run.kind, step=step,
                               action=run.context.get("action"), attempt=state["attempts"])
                from app.services.foundation_controls import check_flag, require_processing

                await require_processing(db, run.user_id)
                from app.services.queue import admission_feature

                await check_flag(db, admission_feature(run.context.get("action", "")))
                await check_flag(db, run.context.get("action") or run.kind)
                snapshot = run.context.get("foundation_snapshot", {})
                if snapshot.get("account_id"):
                    active_account = await db.scalar(
                        select(InstagramAccount).where(InstagramAccount.user_id == run.user_id)
                    )
                    if (
                        not active_account
                        or active_account.id != snapshot["account_id"]
                        or active_account.ig_user_id != snapshot.get("provider_user_id")
                    ):
                        raise AppError(
                            "ACCOUNT_CONTEXT_CHANGED",
                            "Create a new job for the current connected account",
                            409,
                        )
                result, warnings = await asyncio.wait_for(
                    _run_pipeline_with_progress(db, redis, run, step), timeout=1500
                )
                await db.refresh(run, with_for_update=True)
                if run.status == "cancelled":
                    return
                if step == "QUESTIONNAIRE" and result is None:
                    run.status = "waiting_questionnaire"
                    run.steps = {**run.steps, step: {**state, "status": "waiting", "progress": 0, "stage": "waiting_questionnaire"}}
                    await db.commit()
                    return
                run.context = {**run.context, step: result, "result": result}
                run.warnings = list(dict.fromkeys([*run.warnings, *warnings]))
                # Build the completed state from scratch, keeping only
                # attempts: a stale "error"/"error_details" from a
                # previous failed attempt must not survive onto a
                # completed record (job 90b89de7 completed with a stale
                # error LLM_INVALID_OUTPUT still on the record).
                run.steps = {
                    **run.steps,
                    step: {
                        "status": "completed",
                        "progress": 100,
                        "stage": "done",
                        "attempts": state["attempts"],
                    },
                }
                run.status = (
                    "completed"
                    if all(v["status"] == "completed" for v in run.steps.values())
                    else "queued"
                )
                calls = (await db.scalars(select(LLMCall).where(LLMCall.run_id == run.id))).all()
                from app.services.operations import finite_nonnegative

                run.cost_totals = {
                    "llm_reported_usd": sum(
                        float(c.usage["cost"])
                        for c in calls
                        if finite_nonnegative(c.usage.get("cost"))
                    ),
                    "llm_tokens": sum(
                        int(c.usage["total_tokens"])
                        for c in calls
                        if finite_nonnegative(c.usage.get("total_tokens"))
                    ),
                    "unpriced_calls": sum(
                        1 for c in calls if not finite_nonnegative(c.usage.get("cost"))
                    ),
                }
                run.updated_at = now()
                await db.commit()
                structlog.get_logger().info(
                    "job_step_completed", run_id=run_id, kind=run.kind, step=step,
                    progress=100, stage="done", status=run.status,
                )
                if debug_enabled() and initial_job(run):
                    debug_emit("job_debug_result", body=result, job_id=run_id, kind=run.kind,
                               step=step, status=run.status, warnings=run.warnings,
                               has_result=result is not None)
                if run.status == "queued":
                    await safe_dispatch(redis, run)
            except Exception as exc:
                await db.rollback()
                if isinstance(exc, AppError) and exc.code == "IG_RECONNECT_REQUIRED":
                    from app.services.ingestion import mark_connection_failure

                    failed_run = await db.get(AuditRun, run_id)
                    if not failed_run:
                        return
                    await mark_connection_failure(db, failed_run.user_id, exc.code)
                run = await db.get(AuditRun, run_id, populate_existing=True, with_for_update=True)
                if not run or run.status == "cancelled":
                    return
                code = exc.code if isinstance(exc, AppError) else "STEP_FAILED"
                retryable = code in {
                    "STEP_FAILED",
                    "LLM_UNAVAILABLE",
                    "INFLUENCER_SCRAPE_FAILED",
                    "ANALYSIS_COVERAGE",
                }
                if code == "SCRAPE_ERROR" and isinstance(exc, AppError):
                    retryable = exc.details.get("retry_safe") is True
                retry = retryable and state["attempts"] < 3
                run.steps = {
                    **run.steps,
                    step: {
                        **state,
                        "status": "pending" if retry else "failed",
                        "stage": "failed",
                        "error": code,
                        "error_details": exc.details if isinstance(exc, AppError) else {},
                    },
                }
                run.status, run.updated_at = ("queued" if retry else "failed"), now()
                if run.context.get("action") in {
                    "ingest_content",
                    "caption_extract",
                    "content_understanding",
                }:
                    from app.models.engine import IngestedPost

                    post_id = run.context.get("ingested_post_id") or run.context.get(
                        "input", {}
                    ).get("post_id")
                    post = await db.get(IngestedPost, post_id) if post_id else None
                    if post and post.user_id == run.user_id:
                        prefix = (
                            "understanding"
                            if run.context.get("action") == "content_understanding"
                            else "caption_extraction"
                            if run.context.get("action") == "caption_extract"
                            else "analysis"
                        )
                        post.data = {
                            **post.data,
                            prefix + "_state": "pending" if retry else "failed",
                            prefix + "_error": code,
                        }
                await db.commit()
                structlog.get_logger().warning("step_failed", run_id=run_id, step=step, code=code)
                if debug_enabled() and initial_job(run):
                    debug_emit("job_debug_failed", body=run.steps[step].get("error_details"),
                               job_id=run_id, kind=run.kind, step=step, status=run.status,
                               error_code=code, retry=retry, error_type=type(exc).__name__)
                if retry:
                    await redis.enqueue_job(
                        "run_step",
                        run.id,
                        step,
                        _job_id=f"{run.id}:{step}:{state['attempts']}",
                        _defer_by=timedelta(seconds=10 * state["attempts"]),
                    )
        finally:
            # The per-user lock is held for the whole step and released
            # here, after the step finished or failed; wake_next_job runs
            # after the release so the next queued job can claim it. A
            # woken job that still finds the lock busy just returns with
            # job_lock_busy and is retried by recover_jobs, which only
            # re-dispatches queued rows.
            if not claim_released:
                try:
                    await lock.release()
                except Exception:
                    pass
            try:
                await wake_next_job(redis, user_id, run_id)
            except Exception:
                structlog.get_logger().warning("job_wakeup_failed", run_id=run_id)
            if run and debug_enabled() and initial_job(run):
                debug_emit("job_debug_timing", job_id=run_id, kind=run.kind, step=step,
                           elapsed_ms=round((monotonic() - started) * 1000))
            # SLA timing (client targets): record every finished step under
            # its surface so /admin/sla-report measures real p95s. Telemetry
            # only — never a reason to fail the job.
            try:
                if run is not None:
                    action = str((run.context or {}).get("action") or "")
                    surface = (
                        "daily3"
                        if "daily" in action or "daily" in run.kind
                        else "sync"
                        if action in {"ingest_content", "sync", "refresh"}
                        or "ingest" in run.kind
                        else "analysis"
                    )
                    record_job_timing(surface, monotonic() - started)
            except Exception:
                pass


async def refresh_instagram_tokens(ctx):
    async with Session() as db:
        accounts = (
            await db.scalars(
                select(InstagramAccount.id).where(
                    InstagramAccount.expires_at < now() + timedelta(days=7),
                    InstagramAccount.expires_at > now(),
                    InstagramAccount.last_sync < now() - timedelta(days=1),
                )
            )
        ).all()
        for account_id in accounts:
            account = await db.get(InstagramAccount, account_id, populate_existing=True)
            if not account:
                continue
            owner_id = account.user_id
            try:
                from app.services.foundation_controls import require_processing

                await require_processing(db, owner_id)
                await InstagramService().refresh(account)
                await db.commit()
            except AppError as exc:
                await db.rollback()
                from app.services.ingestion import mark_connection_failure

                await mark_connection_failure(db, owner_id, exc.code)
                structlog.get_logger().warning("instagram_refresh_failed")
        await db.execute(delete(ScrapeCache).where(ScrapeCache.expires_at < now()))
        await db.commit()


async def process_publish(ctx, job_id):
    from app.models.engine import PublishingJob
    from app.services.publishing import PublishingService

    async with Session() as db:
        row = await db.get(PublishingJob, job_id)
        if not row:
            return
        async with ctx["redis"].lock(f"worker:user:{row.user_id}", timeout=600, blocking_timeout=1):
            try:
                return await PublishingService(db, row.user_id).process(job_id)
            except AppError as exc:
                await db.rollback()
                await db.refresh(row)
                row.status, row.data = "held", {**row.data, "error": exc.code}
                await db.commit()
                return {"id": row.id, "status": row.status, "error": exc.code}


async def dispatch_publications(ctx):
    from app.models.engine import PublishingJob

    async with Session() as db:
        rows = (
            await db.scalars(
                select(PublishingJob)
                .where(
                    PublishingJob.scheduled_at <= now(),
                    PublishingJob.status.in_(
                        ["scheduled", "processing", "uncertain", "submitting"]
                    ),
                )
                .limit(100)
            )
        ).all()
        for row in rows:
            await ctx["redis"].enqueue_job(
                "process_publish", row.id, _job_id=f"publish:{row.id}:{row.status}"
            )


async def cleanup_drafts(ctx):
    from app.services.privacy import cleanup_expired

    async with Session() as db:
        await cleanup_expired(db)


async def dispatch_daily_deliveries(ctx):
    from app.models.engine import CreatorProfile
    from app.services.delivery import enqueue_delivery, enqueue_story_delivery

    cursor = ""
    while True:
        async with Session() as db:
            users = (
                await db.scalars(
                    select(CreatorProfile.user_id)
                    .where(CreatorProfile.user_id > cursor)
                    .order_by(CreatorProfile.user_id)
                    .limit(100)
                )
            ).all()
        if not users:
            break
        for user_id in users:
            async with Session() as db:
                try:
                    await enqueue_delivery(db, ctx["redis"], user_id)
                    await enqueue_story_delivery(db, ctx["redis"], user_id)
                except AppError as exc:
                    await db.rollback()
                    structlog.get_logger().info("daily_delivery_deferred", code=exc.code)
        cursor = users[-1]


async def refresh_post_metrics(ctx, publication_id):
    from app.models.engine import Publication
    from app.services.metric_refresh import capture_metrics

    async with Session() as db:
        publication = await db.get(Publication, publication_id)
        if not publication:
            return
        owner_id = publication.user_id
        lock = ctx["redis"].lock(
            f"worker:user:{publication.user_id}", timeout=180, blocking_timeout=1
        )
        if not await lock.acquire():
            return
        try:
            from app.services.foundation_controls import check_flag, require_processing

            await require_processing(db, owner_id)
            await check_flag(db, "creator")
            result = await capture_metrics(db, publication.user_id, publication_id)
            await db.commit()
            return result
        except AppError as exc:
            await db.rollback()
            from app.services.ingestion import mark_connection_failure

            await mark_connection_failure(db, owner_id, exc.code)
            structlog.get_logger().info("metric_refresh_deferred", code=exc.code)
            return {"status": "deferred", "error": exc.code}
        finally:
            await lock.release()


async def dispatch_metric_refreshes(ctx):
    from app.models.engine import Outcome, Publication
    from app.services.engine_policy import aware
    from app.services.metric_refresh import due_checkpoint

    settings = get_settings()
    if not settings.metric_refresh_enabled:
        return
    cursor = ""
    while True:
        async with Session() as db:
            rows = (
                await db.execute(
                    select(Publication, InstagramAccount)
                    .join(InstagramAccount, Publication.user_id == InstagramAccount.user_id)
                    .where(
                        Publication.id > cursor,
                        Publication.verified.is_(True),
                        InstagramAccount.expires_at > now(),
                    )
                    .order_by(Publication.id)
                    .limit(100)
                )
            ).all()
            if not rows:
                break
            for publication, account in rows:
                if publication.data.get("availability") == "removed":
                    continue
                if publication.data.get("account_id") != account.id:
                    continue
                if publication.data.get("provider_user_id") != account.ig_user_id:
                    continue
                checkpoint = due_checkpoint(
                    aware(publication.published_at), now(), settings.outcome_capture_grace_hours
                )
                if not checkpoint:
                    continue
                captured = await db.scalar(
                    select(Outcome.id).where(
                        Outcome.publication_id == publication.id, Outcome.checkpoint == checkpoint
                    )
                )
                if not captured:
                    await ctx["redis"].enqueue_job(
                        "refresh_post_metrics",
                        publication.id,
                        _job_id=f"metrics:{publication.id}:{checkpoint}",
                    )
            cursor = rows[-1][0].id


async def dispatch_instagram_discovery(ctx):
    from app.models.engine import AccountSync, EngineEvent
    from app.services.engine_policy import aware, fingerprint
    from app.services.queue import create_job

    cursor = ""
    while True:
        async with Session() as db:
            state_ids = (
                await db.scalars(
                    select(AccountSync.id)
                    .where(AccountSync.id > cursor)
                    .order_by(AccountSync.id)
                    .limit(100)
                )
            ).all()
            if not state_ids:
                return
            for state_id in state_ids:
                state = await db.get(AccountSync, state_id, populate_existing=True)
                if not state:
                    continue
                account = await db.get(InstagramAccount, state.account_id)
                if (
                    not account
                    or account.ig_user_id != state.provider_user_id
                    or aware(account.expires_at) <= now()
                ):
                    continue
                if (
                    not state.data.get("automatic_discovery")
                    or state.data.get("connection_status") == "reconnect_required"
                ):
                    continue
                last = state.data.get("last_sync")
                if last:
                    from datetime import datetime

                    if now() - aware(datetime.fromisoformat(last)) < timedelta(hours=24):
                        continue
                key = "scheduled-ingestion:" + fingerprint([state.id, now().date().isoformat()])
                if await db.scalar(
                    select(EngineEvent.id).where(
                        EngineEvent.user_id == state.user_id, EngineEvent.event_key == key
                    )
                ):
                    continue
                try:
                    job = await create_job(
                        db,
                        ctx["redis"],
                        state.user_id,
                        "engine",
                        {
                            "action": "instagram_sync",
                            "ingestion_admission": True,
                            "input": {"mode": "discover"},
                        },
                        commit=False,
                    )
                    db.add(
                        EngineEvent(
                            user_id=state.user_id,
                            kind="scheduled_ingestion",
                            event_key=key,
                            subject_id=state.id,
                            data={"job_id": job.id},
                        )
                    )
                    await db.commit()
                except AppError as exc:
                    await db.rollback()
                    structlog.get_logger().info("instagram_discovery_deferred", code=exc.code)
            cursor = state_ids[-1]


async def dispatch_creator_identity(ctx):
    from zoneinfo import ZoneInfo

    from app.models.engine import AccountSync, CreatorProfile, EngineEvent, IngestedPost
    from app.services.engine_policy import aware, fingerprint
    from app.services.queue import create_job

    cursor = ""
    while True:
        async with Session() as db:
            ids = (
                await db.scalars(
                    select(AccountSync.id)
                    .where(AccountSync.id > cursor)
                    .order_by(AccountSync.id)
                    .limit(100)
                )
            ).all()
            if not ids:
                return
            for state_id in ids:
                state = await db.get(AccountSync, state_id)
                if not state or not state.data.get("bootstrapped_at"):
                    continue
                linked = await db.get(InstagramAccount, state.account_id)
                if (
                    not linked
                    or linked.ig_user_id != state.provider_user_id
                    or aware(linked.expires_at) <= now()
                ):
                    continue
                pending = await db.scalar(
                    select(func.count())
                    .select_from(IngestedPost)
                    .where(
                        IngestedPost.account_id == linked.id,
                        IngestedPost.provider_user_id == linked.ig_user_id,
                        or_(
                            IngestedPost.data["analysis_state"].as_string() == "pending",
                            IngestedPost.data["understanding_state"].as_string() == "pending",
                        ),
                    )
                )
                if pending:
                    continue
                profile = await db.scalar(
                    select(CreatorProfile).where(CreatorProfile.user_id == state.user_id)
                )
                day = now().astimezone(ZoneInfo(profile.timezone if profile else "UTC")).date()
                key = "identity-day:" + fingerprint([linked.id, linked.ig_user_id, str(day)])
                owner_id = state.user_id
                if await db.scalar(
                    select(EngineEvent.id).where(
                        EngineEvent.user_id == owner_id, EngineEvent.event_key == key
                    )
                ):
                    continue
                try:
                    job = await create_job(
                        db,
                        ctx["redis"],
                        owner_id,
                        "engine",
                        {"action": "identity_refresh"},
                        commit=False,
                    )
                    db.add(
                        EngineEvent(
                            user_id=owner_id,
                            kind="identity_refresh_scheduled",
                            event_key=key,
                            subject_id=state_id,
                            data={"job_id": job.id, "day": str(day)},
                        )
                    )
                    await db.commit()
                except (AppError, IntegrityError):
                    await db.rollback()
                    structlog.get_logger().info("creator_identity_deferred")
            cursor = ids[-1]


async def worker_startup(ctx):
    # Token refresh URLs must not be emitted by HTTP client INFO logging.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def worker_shutdown(ctx):
    # Release pooled resources so restarts/deploys do not strand sockets.
    from app.db.session import engine
    from app.services.apify import close_shared_apify_client
    from app.services.http_pool import close_http_client

    await close_http_client()
    await close_shared_apify_client()
    await engine.dispose()


async def housekeeping(ctx):
    """Daily bounded-growth pruning (caches, tokens, idempotency, LLM logs)."""
    from datetime import timedelta

    from sqlalchemy import delete

    from app.core.config import get_settings
    from app.models.engine import EngineRequest
    from app.models.entities import LLMCall, RefreshToken, ScrapeCache
    from app.services.llm_cache import prune_expired

    s = get_settings()
    async with Session() as db:
        result = await prune_expired(db)
        for model, cutoff in (
            (RefreshToken, now()),
            (ScrapeCache, now()),
            (EngineRequest, now() - timedelta(days=7)),
            (LLMCall, now() - timedelta(days=s.llm_call_retention_days)),
        ):
            col = model.expires_at if hasattr(model, "expires_at") else model.created_at
            r = await db.execute(delete(model).where(col <= cutoff))
            result[model.__tablename__] = r.rowcount or 0
        await db.commit()
    structlog.get_logger().info("housekeeping_done", **result)
    return result


async def _completion_for_each_user(fn, *, limit=1000):
    """Bounded per-user completion cron helper; one bad user never blocks rest."""
    from app.models.entities import User

    done = 0
    async with Session() as db:
        user_ids = list((await db.scalars(select(User.id).limit(limit))).all())
    for user_id in user_ids:
        try:
            async with Session() as db:
                await fn(db, user_id)
                await db.commit()
            done += 1
        except Exception:
            structlog.get_logger().warning("completion_cron_user_failed", user_id=user_id)
    return {"users_processed": done, "users_total": len(user_ids)}


async def completion_monthly_rotation(ctx):
    """F043: monthly leader rotation (service itself gates on 30-day cadence)."""
    from app.services.completion_leaders import run_monthly_rotation

    async with Session() as db:
        result = await run_monthly_rotation(db, actor="cron")
        await db.commit()
    return result


async def completion_scheduled_reports(ctx):
    """F124/F125: issue due weekly/monthly reports per user (idempotent)."""
    from app.services.completion_reports import CompletionReportsService

    return await _completion_for_each_user(
        lambda db, uid: CompletionReportsService(db, uid).run_scheduled_reports()
    )


async def completion_dna_snapshots(ctx):
    """F032: monthly Creative DNA snapshot per user (idempotent per month)."""
    from app.services.completion_media import run_due_dna_snapshot

    return await _completion_for_each_user(run_due_dna_snapshot)


async def completion_spike_proposals(ctx):
    """F034: viral-spike Reignite proposals (consent-gated, never auto-send)."""
    from app.services.completion_audience import run_spike_proposal_job

    return await _completion_for_each_user(run_spike_proposal_job)


async def completion_audience_sweep(ctx):
    """F075: expire stale audience requests."""
    from app.services.completion_audience import sweep_expired_requests

    return await _completion_for_each_user(sweep_expired_requests)


# --- Pivot v4 slice B: F044/F069/F077/F144 worker execution -----------------
# Bounded batches with rotating cursors; short claim locks only, never held
# during external/LLM calls (see app/services/v4_workers.py). Apify off is
# an explicit unavailable outcome in the service, never a scrape fallback.


async def completion_fingerprint_refresh(ctx):
    """F044: auto-refresh due niche fingerprint/tone profiles (bounded)."""
    from app.services.v4_workers import run_fingerprint_refresh_batch

    return await run_fingerprint_refresh_batch(Session, ctx["redis"])


async def completion_own_comment_collection(ctx):
    """F069: execute scheduled own-post comment collection (bounded)."""
    from app.services.v4_workers import run_own_comment_collection_batch

    return await run_own_comment_collection_batch(Session, ctx["redis"])


async def completion_external_comment_collection(ctx):
    """F077: execute queued leader/trend comment evidence plans (bounded)."""
    from app.services.v4_workers import run_external_comment_collection_batch

    return await run_external_comment_collection_batch(Session, ctx["redis"])


async def completion_profile_analysis_queue(ctx):
    """F144: execute queued user-initiated profile analyses (bounded)."""
    from app.services.v4_workers import run_profile_analysis_batch

    return await run_profile_analysis_batch(Session, ctx["redis"])


async def v4_refresh_fingerprint(ctx, user_id):
    from app.services.v4_workers import refresh_fingerprint_for_user

    async with Session() as db:
        return await refresh_fingerprint_for_user(db, ctx["redis"], user_id)


async def v4_collect_own_comments(ctx, user_id):
    from app.services.v4_workers import collect_own_comments_for_user

    async with Session() as db:
        return await collect_own_comments_for_user(db, ctx["redis"], user_id)


async def v4_collect_external_comments(ctx, user_id):
    from app.services.v4_workers import collect_external_comments_for_user

    async with Session() as db:
        return await collect_external_comments_for_user(db, ctx["redis"], user_id)


async def v4_execute_profile_analysis(ctx, user_id, analysis_id):
    from app.services.v4_workers import execute_profile_analysis

    async with Session() as db:
        return await execute_profile_analysis(db, ctx["redis"], user_id, analysis_id)


async def completion_embeddings_backfill(ctx):
    """F039/F101: daily bounded tenant-scoped embedding backfill (key-gated)."""
    from app.services.embeddings import backfill_embeddings
    from app.services.llm import LLMClient

    async def _one(db, uid):
        return await backfill_embeddings(db, LLMClient(db, uid), user_id=uid, limit=50)

    return await _completion_for_each_user(_one)


async def completion_trend_recalibration(ctx):
    """F085: weekly trend-index recalibration from stored outcomes."""
    from app.services.v4_data import recalibrate_all_trend_indices

    async with Session() as db:
        result = await recalibrate_all_trend_indices(db)
        await db.commit()
    return result


async def completion_cohort_priors(ctx):
    """F119: weekly cohort-prior computation (consent + min-size gated)."""
    from app.services.v4_data import compute_cohort_prior

    results = {}
    async with Session() as db:
        for platform in ("instagram", "tiktok", "youtube", "facebook", "x"):
            try:
                results[platform] = await compute_cohort_prior(
                    db, platform=platform, actor="cron"
                )
            except Exception:
                results[platform] = {"available": False, "reason": "compute_failed"}
        await db.commit()
    return results


class WorkerSettings:
    on_startup = worker_startup
    on_shutdown = worker_shutdown
    functions = [
        run_step,
        process_publish,
        refresh_post_metrics,
        v4_refresh_fingerprint,
        v4_collect_own_comments,
        v4_collect_external_comments,
        v4_execute_profile_analysis,
    ]
    cron_jobs = [
        cron(recover_jobs, second={0, 30}, run_at_startup=True),
        cron(refresh_instagram_tokens, hour=3, minute=0),
        cron(dispatch_publications, second=15),
        cron(cleanup_drafts, hour=3, minute=30),
        cron(dispatch_daily_deliveries, minute=set(range(0, 60, 5)), second=45),
        cron(dispatch_metric_refreshes, minute=set(range(0, 60, 10)), second=20),
        cron(dispatch_instagram_discovery, minute=set(range(0, 60, 15)), second=25),
        cron(dispatch_creator_identity, minute=set(range(0, 60, 15)), second=35),
        cron(housekeeping, hour=4, minute=0),
        cron(completion_monthly_rotation, day=1, hour=4, minute=15),
        cron(completion_scheduled_reports, hour=5, minute=0),
        cron(completion_dna_snapshots, day=1, hour=5, minute=30),
        cron(completion_spike_proposals, hour=6, minute=0),
        cron(completion_audience_sweep, weekday=0, hour=6, minute=30),
        # v4 slice B (F044 daily due-check; F069/F077 6-hourly bounded
        # collection; F144 5-minutely queue drain for user-initiated work).
        cron(completion_fingerprint_refresh, hour=4, minute=45),
        cron(completion_own_comment_collection, hour={0, 6, 12, 18}, minute=50),
        cron(completion_external_comment_collection, hour={1, 7, 13, 19}, minute=50),
        cron(completion_profile_analysis_queue, minute=set(range(0, 60, 5)), second=40),
        cron(completion_embeddings_backfill, hour=2, minute=40),
        cron(completion_trend_recalibration, weekday=1, hour=6, minute=45),
        cron(completion_cohort_priors, weekday=2, hour=6, minute=50),
    ]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 8
    job_timeout = 1600
    keep_result = 0
    max_tries = 3
    allow_abort_jobs = True
