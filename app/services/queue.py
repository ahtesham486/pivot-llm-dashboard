from datetime import timedelta

from sqlalchemy import and_, func, select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.entities import AuditRun, InstagramAccount, User, now
from app.services import foundation_events as _foundation_events  # noqa: F401

STEPS = [
    "PROFILE",
    "REELS_ANALYSIS",
    "INFLUENCERS",
    "DEEP_DIVE",
    "QUESTIONNAIRE",
    "AUDIT_GENERATION",
    "MEMORY_UPDATE",
]
KIND_STEPS = {
    "audit": STEPS,
    "profile": ["PROFILE"],
    "reels": ["PROFILE", "REELS_ANALYSIS"],
    # Reuses saved reels / prior REELS_ANALYSIS — does not re-scrape the full set.
    "deep_dive": ["DEEP_DIVE"],
    "influencer": ["INFLUENCERS"],
    "influencer_add": ["INFLUENCER_ADD"],
    "influencer_select": ["INFLUENCER_SELECT"],
    "suggest": ["SUGGEST"],
    "regenerate": ["REGENERATE"],
    # Three full ContentPiece scripts from prior analysis + memory (no Apify).
    "recommendations": ["RECOMMENDATIONS"],
    "memory": ["MEMORY_UPDATE"],
    "engine": ["ENGINE"],
}


def lock_key_for(kind, user_id, action=None):
    """Redis single-flight lock key for a run.

    Suggest runs get their own key: Pipeline.suggest() reads only the
    questionnaire and calls OpenAI web search + the suggest LLM — it never
    touches analysed posts, SourceEvidence, or account state, and writes
    only its own job result. Holding the shared per-user lock for it made
    the first-bootstrap autosuggestion screen wait ~2m51s behind 4 serial
    ingest_content jobs (Dec 4 live run) for work it does not need.

    Every other kind, including Daily 3, Stories, and regenerate, keeps the
    shared worker:user:{id} key. Separate keys let two ENGINE steps commit
    on one worker at the same time; the live 2026-12-21 run then failed
    with "deque mutated during iteration" during session flush.
    """
    if kind == "suggest":
        return f"worker:suggest:{user_id}"
    return f"worker:user:{user_id}"


def admission_feature(action):
    return (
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


async def create_job(db, redis, user_id, kind, context=None, *, commit=True):
    from app.services.entitlements import require_feature
    from app.services.foundation_controls import active_policy, check_flag, require_processing

    await require_processing(db, user_id)
    from app.models.engine import EngineRequest
    from app.services.engine_policy import fingerprint

    request_key = db.info.get("request_idempotency_key")
    request_digest = fingerprint(context or {})

    action = (context or {}).get("action", "")
    feature = admission_feature(action)
    await require_feature(db, user_id, feature)
    await check_flag(db, feature)
    platform_policy = await active_policy(db)
    identity = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    context = {
        **(context or {}),
        "_admission_feature": admission_feature(action),
        "foundation_snapshot": {
            "engine_version": "stage-zero-v1",
            "account_id": identity.id if identity else None,
            "provider_user_id": identity.ig_user_id if identity else None,
            "platform_policy_version": platform_policy.version if platform_policy else 0,
            "platform_policy": platform_policy.data if platform_policy else None,
        },
    }
    # Row lock serializes daily quota decisions across API processes.
    if not await db.scalar(select(User).where(User.id == user_id).with_for_update()):
        raise AppError("AUTH_REQUIRED", "Account no longer exists", 401)
    operation = f"queue:{kind}:{action}"[:60]
    if request_key:
        prior = await db.scalar(
            select(EngineRequest).where(
                EngineRequest.user_id == user_id,
                EngineRequest.operation == operation,
                EngineRequest.request_key == request_key,
            )
        )
        if prior:
            if prior.fingerprint != request_digest:
                raise AppError(
                    "IDEMPOTENCY_CONFLICT", "Request key already has different input", 409
                )
            existing = await db.scalar(
                select(AuditRun).where(
                    AuditRun.id == prior.result["job_id"], AuditRun.user_id == user_id
                )
            )
            if not existing:
                raise AppError("JOB_EXPIRED", "The original job is no longer retained", 410)
            return existing
    s = get_settings()
    midnight = now().replace(hour=0, minute=0, second=0, microsecond=0)
    query = (
        select(func.count())
        .select_from(AuditRun)
        .where(AuditRun.user_id == user_id, AuditRun.created_at >= midnight)
    )
    ingestion_job = (
        kind == "engine"
        and action
        in {"ingest_content", "instagram_sync", "caption_extract", "content_understanding"}
        and (context or {}).get("ingestion_admission") is True
    )
    if kind == "audit":
        count = await db.scalar(query.where(AuditRun.kind == "audit"))
        limit = s.daily_audit_limit
    else:
        action_column = func.coalesce(AuditRun.context["action"].as_string(), "")
        planner_rows = and_(AuditRun.kind == "engine", action_column.startswith("planner_"))
        ingestion_rows = and_(
            AuditRun.kind == "engine",
            action_column.in_(
                ["ingest_content", "instagram_sync", "caption_extract", "content_understanding"]
            ),
            AuditRun.context["ingestion_admission"].as_boolean().is_(True),
        )
        metric_rows = and_(
            AuditRun.kind == "engine", action_column.in_(["metrics_sync", "metrics_refresh"])
        )
        metric_job = kind == "engine" and action in {"metrics_sync", "metrics_refresh"}
        count = await db.scalar(
            query.where(
                metric_rows
                if metric_job
                else and_(AuditRun.kind != "audit", ~planner_rows, ~metric_rows, ~ingestion_rows)
            )
        )
        limit = s.daily_metric_job_limit if metric_job else s.daily_job_limit
    planner_job = kind == "engine" and (context or {}).get("action", "").startswith("planner_")
    if not planner_job and not ingestion_job and (count or 0) >= limit:
        raise AppError("DAILY_LIMIT", "Daily job allowance reached", 429)
    if kind in {"audit", "profile", "reels", "deep_dive", "recommendations"}:
        account = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user_id)
        )
        if not account or account.expires_at.timestamp() <= now().timestamp():
            raise AppError(
                "PREREQUISITES_MISSING", "Connect Instagram first", 422, missing=["instagram"]
            )
    run = AuditRun(
        user_id=user_id,
        kind=kind,
        context=context or {},
        status="queued",
        steps={
            step: {"status": "pending", "progress": 0, "attempts": 0} for step in KIND_STEPS[kind]
        },
    )
    db.add(run)
    await db.flush()
    # Plan quota enforcement in the same transaction as job creation
    # (no-op when the plan defines no quota; idempotent replays return
    # earlier and never double-consume).
    from app.services.entitlements import consume_quota

    await consume_quota(
        db, user_id, "daily3_per_day" if action == "daily3" else "jobs_per_day",
        commit=False,
    )
    if request_key:
        db.add(
            EngineRequest(
                user_id=user_id,
                operation=operation,
                request_key=request_key,
                fingerprint=request_digest,
                result={"job_id": run.id},
            )
        )
    if not commit:
        return run
    await db.commit()
    # The committed row is a durable outbox. A cron dispatcher recovers failed enqueue attempts.
    try:
        await dispatch(redis, run)
    except Exception:
        pass
    return run


async def safe_dispatch(redis, run):
    try:
        await dispatch(redis, run)
    except Exception:
        pass  # The durable outbox is retried by recover_jobs.


async def dispatch(redis, run):
    for step in KIND_STEPS[run.kind]:
        state = run.steps.get(step, {})
        if state.get("status") == "completed":
            continue
        # Single-flight: a step already running has a live worker holding
        # the per-user lock (see run_step). Re-dispatching it would claim
        # the same step a second time, reset its progress to 10, and let
        # two attempts collide on the same DB row — Dec 4 Daily 3 job
        # 475dd9b1: recover_jobs re-dispatched a running ENGINE step after
        # 30 s of no updated_at, attempts 2 and 3 then deadlocked on
        # INSERT INTO engine_events. Only queued/pending steps dispatch.
        if run.status == "running" and state.get("status") == "running":
            return None
        attempt = state.get("attempts", 0)
        return await redis.enqueue_job(
            "run_step", run.id, step, _job_id=f"{run.id}:{step}:{attempt}"
        )
    return None


async def recover_jobs(ctx):
    from app.db.session import Session

    async with Session() as db:
        # Zombie "running" jobs (worker crash / dead Redis lock) must not sit
        # forever at 0% — requeue briefly, then fail with a clear code.
        stuck_cutoff = now() - timedelta(minutes=12)
        stuck = (
            await db.scalars(
                select(AuditRun).where(
                    AuditRun.status == "running",
                    AuditRun.updated_at < stuck_cutoff,
                )
            )
        ).all()
        for run in stuck:
            steps = dict(run.steps or {})
            attempts = 0
            for state in steps.values():
                if isinstance(state, dict):
                    attempts = max(attempts, int(state.get("attempts") or 0))
            if attempts >= 3:
                run.status = "failed"
                run.updated_at = now()
                run.steps = {
                    name: {
                        **(state if isinstance(state, dict) else {}),
                        "status": "failed",
                        "error": "JOB_STUCK_TIMEOUT",
                        "error_details": {
                            "message": "Background work stopped responding. Retry from Dashboard.",
                        },
                    }
                    for name, state in (
                        steps.items()
                        if steps
                        else {"ENGINE": {"status": "failed", "attempts": 3}}.items()
                    )
                }
                if run.context.get("action") in {
                    "ingest_content",
                    "caption_extract",
                    "content_understanding",
                    "instagram_sync",
                    "bootstrap",
                }:
                    run.warnings = list(
                        dict.fromkeys(
                            [
                                *list(run.warnings or []),
                                "Analysis stalled and was marked failed so the UI can show an error.",
                            ]
                        )
                    )
            else:
                healed = {}
                for name, state in (
                    steps.items()
                    if steps
                    else {"ENGINE": {"status": "pending", "attempts": 0}}.items()
                ):
                    current = state if isinstance(state, dict) else {}
                    if current.get("status") == "running":
                        healed[name] = {
                            **current,
                            "status": "pending",
                            "error": "JOB_RECOVERED",
                        }
                    else:
                        healed[name] = current
                run.steps = healed
                run.status = "queued"
                run.updated_at = now()
            # Drop a stale lock so recovered work can start. The key
            # matches the run's kind: suggest runs hold their own
            # worker:suggest:{id} key (see lock_key_for), not the shared
            # per-user key, so deleting the wrong one would leave a stuck
            # suggest run locked forever — or free a running engine step.
            try:
                await ctx["redis"].delete(
                    lock_key_for(run.kind, run.user_id, (run.context or {}).get("action"))
                )
            except Exception:
                pass
        if stuck:
            await db.commit()

        cursor = ""
        cutoff = now() - timedelta(seconds=30)
        while True:
            rows = (
                await db.scalars(
                    select(AuditRun)
                    .where(
                        # Queued rows only. A running row whose updated_at
                        # is stale is NOT re-dispatched here: an ENGINE step
                        # doing LLM calls writes nothing for 30+ s at a time
                        # (one candidates call is ~11 s, repair + fallback
                        # ~30 s), and re-dispatching it created the Dec 4
                        # duplicate-attempt deadlock on job 475dd9b1. A
                        # genuinely stuck running job is handled by the
                        # 12-minute stuck logic above, not by this loop.
                        AuditRun.status == "queued",
                        AuditRun.updated_at < cutoff,
                        AuditRun.id > cursor,
                    )
                    .order_by(AuditRun.id)
                    .limit(100)
                )
            ).all()
            if not rows:
                break
            for run in rows:
                await dispatch(ctx["redis"], run)
            cursor = rows[-1].id
