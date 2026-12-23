# Pivot v2 — Gap Matrix, Root Causes & Fixes (2026-12-13)

Audit of `Pivot-llm-model` @ `bf25a04` (30,322 lines app, 10,158 lines tests,
244 route decorators, 53 tables). Repo's own `FEATURE-API-MAP.json` ledger:
42/144 IMPLEMENTED, 9 pending validation, 61 PARTIAL, 23 MISSING, 1 BLOCKED,
8 DEFERRED. Baseline tests on HEAD: **312 passed, 8 failed, 5 skipped**
(pre-existing failures listed at the end).

## Root cause A — Daily 3 works day 1, empty/fails next day

Ranked, with evidence at audit time:

1. **Nothing enqueued day 2.** `daily_auto_generate` defaulted `False`
   (`app/schemas/engine.py:64`); delivery cron skipped those users
   (`app/services/delivery.py:17`); bootstrap queued Daily 3 once; reads never
   enqueue. → **Fixed:** schema default `True`; missing flag = enabled in
   `delivery_due` (explicit `False` still opts out; story delivery unchanged).
2. **Reused Idempotency-Key replayed day 1's job forever.** `mutation()` stored
   `(user, "job:daily3", key)` with no expiry and Daily 3 context is `{}` daily,
   so a stable client key returned day 1's completed job and `GET /daily3`
   stayed `not_generated`. → **Fixed:** idempotency operation scoped to
   creator-local day (`job:daily3:YYYY-MM-DD`); housekeeping prunes
   `engine_requests` > 7 days.
3. **Freshness dedupe hard-failed day 2.** Unchanged evidence + temperature 0 ⇒
   similar candidates ⇒ all rejected (`recent_content_too_similar`) or
   `DUPLICATE_CONTENT`/`DUPLICATE_HOOKS`, which were not soft codes, so the
   whole job failed permanently with no DailySet. → **Fixed:** duplicate/source
   codes are soft (lane degrades to fallback/previous-package reuse);
   candidates payload carries `brief_day` variation; all-rejected pool falls
   back deterministically; exclusions trimmed to title/hook (prompt no longer
   grows with 30 days of full ideas).
4. **Delivery once-only marker burned the day** even if its job failed; a job
   executed after local midnight returned empty `delivery_expired`.
   → **Fixed:** failed/cancelled delivery job may re-enqueue once (marker
   repointed); stale delivery day generates for the current local day.
5. **Frozen brief / empty candidate pool poisoned retries.** Expired brief ⇒
   `BRIEF_EXPIRED` "wait for tomorrow"; empty pools were cached and replayed.
   → **Fixed:** expired/missing brief refreezes for today (checkpoint updated,
   no duplicate event); empty pools are never cached or replayed.
6. **Fresh pack had no `status` field** (clients could render it not-ready).
   → **Fixed:** `status: ready|partial` always present.
7. **Daily 3 package cache (new).** Every completed pack persists to
   `daily_package_cache` (per user/account/day, evidence + per-lane
   fingerprints, `generated_at`). If a lane cannot generate today, the latest
   previous package's card for that lane is reused and honestly labelled
   `reused_from_day` — Daily 3 is never empty after a first successful day.
   Lane reuse decision is fingerprint-based (`lane_reuse_decision`).

## Root cause B — ~5-day slowdown, only restart recovers

No unbounded in-memory cache was found. Credible mechanisms, all addressed:

1. **DB pool exhaustion.** `create_async_engine(pool_pre_ping=True)` only ⇒
   5+10 connections/process, no recycle/timeout; worker `max_jobs=8`, Daily 3
   holds main + 3 lane sessions across LLM calls, ingestion gathered unbounded
   per-post sessions. → **Fixed:** explicit bounded pool
   (`DB_POOL_SIZE/MAX_OVERFLOW/RECYCLE/TIMEOUT`, statement + idle-in-transaction
   timeouts); ingestion fan-out bounded to 4; `get_db` rolls back on error.
2. **Per-call HTTP clients.** New `httpx.AsyncClient` per LLM attempt (TLS
   handshake every call, no keepalive); Apify clients created per service and
   **never closed** (FD/connection leak). → **Fixed:** one pooled shared client
   (`app/services/http_pool.py`, connection/keepalive limits, LLM semaphore
   `LLM_MAX_CONCURRENCY`), shared Apify client, both closed on API/worker
   shutdown (`on_shutdown` added; previously absent).
3. **Prompt files re-read + hashed on every LLM call** (sync I/O on event loop).
   → **Fixed:** bounded mtime-checked prompt cache; schema JSON `sort_keys`.
4. **Unbounded growth:** Redis no maxmemory (AOF + `noeviction` ⇒ enqueue fails
   when RAM fills), Docker logs no rotation, no retention for LLM calls /
   idempotency / tokens / caches. → **Fixed:** Redis `maxmemory 512mb
   volatile-lru` (TTL keys only; ARQ queue protected) + AOF rewrite bounds;
   compose log rotation 10m×5, `restart: unless-stopped`, API healthcheck,
   dev bind-mount removed; daily 04:00 housekeeping cron prunes expired LLM
   cache, Daily packages, refresh tokens, scrape cache, idempotency >7d,
   LLM calls > `LLM_CALL_RETENTION_DAYS`.
5. **Duplicate Apify provider-run event** crashed sessions with
   `PendingRollbackError` (2 pre-existing test failures). → **Fixed:** guarded
   insert. Whisper model retention and debug-logging volume remain operational
   notes: keep `API_DEBUG_LOGGING=false` in production.

## Caching implemented (Phase 2)

- **Prompt/prefix:** static system+task+schema first, dynamic evidence last
  (already the shape; now schema is sort-key stable), OpenAI
  `prompt_cache_key=pivot:{task}:{prompt_version}`, cached-token accounting in
  metrics when the provider returns it.
- **Exact-match response cache:** `llm_response_cache` (Postgres,
  `ANALYSIS_REUSE_DAYS` window) + Redis short TTL. Key =
  sha256(task|model|prompt_version|evidence_fingerprint|schema_version);
  fingerprint hashes prepared input + memory + raw-input hash, so changed
  evidence misses inherently. Cacheable tasks configurable
  (`LLM_CACHEABLE_TASKS`); fresh-writing tasks excluded. Hit = no provider
  call, output re-validated against current data, consent re-checked first.
  Embeddings use the same cache (identical text never re-embeds).
- **Daily 3 package cache:** see Root cause A.7. Candidate generation for
  unchanged evidence also exact-cache-hits via `engine_candidates`.
- **Analysis reuse:** existing `ANALYSIS_REUSE_DAYS` pipeline reuse kept;
  exact cache adds the structured-output layer; metrics refresh stays separate.
- **pgvector:** embeddings **on by default** (failures non-fatal, key-gated);
  `content_embeddings` table (scope/owner/kind/ref/model/dims/version/hash)
  for Creator DNA fingerprints, content dedupe/similarity, admin leader
  patterns; HNSW cosine indexes (migration 0007) on `user_memories` +
  `content_embeddings`; tenant filter always before distance; semantic cache
  tightly gated (`SEMANTIC_CACHE_ENABLED=false` default, ≥0.985 similarity
  **and** exact evidence fingerprint).
- **Metrics:** `GET /api/v1/admin/metrics` — cache hit rates, LLM
  calls/tokens/latency/cached prompt tokens (bounded in-process counters).

## Gap matrix (before → after this change)

| Area | Before | After |
|---|---|---|
| Admin taxonomy industry/subcategory | Missing | **Implemented** CRUD + parent validation + tree (`/admin/taxonomy`, `/taxonomy`) |
| Leader corpus | Partial (JSON blob, no CRUD/review/rotation) | **Implemented** typed `leader_profiles`: CRUD, review queue (evidence required to approve), tier, rotate (stale/expired), assign (ranked, counted), analyze (stored-evidence, metrics never invented), sync from legacy catalogue blob |
| Creator DNA | Partial (composite view, no snapshot) | **Implemented** versioned snapshots + corrections + fingerprint embedding |
| Content Intelligence | Partial (scattered) | **Implemented** `/content-intelligence/overview|posts|patterns|activity` over existing tables |
| Influencer discovery | Partial, default-off | Unchanged engine path + admin corpus assign; feature-gated in plans |
| Feedback / publication matching / outcomes | Implemented | Unchanged |
| Entitlements | Partial (admin grant, unvalidated, beta default) | **Plan-aware** effective entitlement (trial/grace/expiry), legacy beta default preserved only with no plan/subscription |
| Quotas | Partial (global config) | **Plan quotas** enforced server-side in job admission (`usage_counters`, same transaction, idempotent replays don't double-consume) |
| Dynamic plans | Missing | **Implemented** admin CRUD/archive/seed, monthly/yearly, currency, features/quotas validated vs catalogue, live API+feature catalogue endpoints |
| Stripe | Missing | **Implemented** Checkout + Customer Portal + signed idempotent webhooks (trial/upgrade/downgrade via portal, cancel, past-due grace); honest 503 without keys/price IDs |
| Brands | Partial (manual CRM) | **Registry + programmes + fit** (stored-evidence scoring) + Google discovery registering discovered brands |
| Google APIs | Missing | **Implemented env-gated** Custom Search / YouTube / Places, honest 503 unset |
| Apify fallback | Partial (no flag, late failure) | **`APIFY_ENABLED` + token gate**, early typed `apify_disabled` with `source_path/coverage=metadata_only`; own-content official/metadata degradation unchanged; no direct scraping |
| Social platforms | Instagram only, stub list | **Registry + normalized model** (`platform_accounts/content`): Instagram implemented; TikTok/YouTube/Facebook/X/LinkedIn/Pinterest/Threads/Snapchat registered adapters, honest 503, capability flags documented |
| Admin extras | Partial | Integrations status, metrics, audit log, user list, entitlement view |
| Migrations | 0001–0006 | **0007** additive + reversible, HNSW + hot-path indexes |

Still partial/honest limits: leader live analysis runs through creator jobs
(admin analyze reports stored evidence only); non-Instagram ingestion is
registered, not implemented; Stripe/Google/Apify live calls untested without
keys; semantic cache off by default; 61 PARTIAL / 23 MISSING ledger items
outside this scope (e.g. cohort priors, cold-start modes) remain as the
repo ledger states — this change does not claim them.

## Tests

- Baseline HEAD: 312 passed, **8 failed**, 5 skipped.
- After: **321 passed, 6 failed, 5 skipped** (7 new `tests/test_platform_v2.py`
  + 2 Apify failures fixed). Remaining 6 are pre-existing on HEAD:
  `test_apify` max_items assertion (stale vs intentional two-phase transcript
  fetch), `test_engine` iteration/steering, `test_instagram` exchange,
  `test_llm` repair (proxy-env `InvalidURL` in this VM), `test_weekly_strategy`
  lane attribute. No regressions introduced.
- Docker not available in this VM: compose YAML validated statically,
  Dockerfile healthcheck added; `docker compose up` must be verified on deploy.

## v3 completion update (2026-12-13)

Partial 73 + Missing 22 from the feature audit were implemented in additive
completion modules (`app/services/completion_*.py`, routers wired in
`app/main.py`, migration 0008, completion crons in `app/workers/jobs.py`).
The 6 pre-existing failing tests were fixed (2 code bugs: lineage cap F099,
steering ambiguity; 1 code guard + stale mock weekly; stale Apify assertion
vs two-phase fetch; proxy-env test isolation for Instagram/LLM).
Re-audit: **118 Fully / 25 Partial / 0 Missing / 1 Blocked (F033)** —
full table in `docs/FEATURE-STATUS-144.md`. Tests: **445 passed / 0 failed /
5 skipped**. OpenAPI: 465 paths / 507 operations.

## v4 completion update (2026-12-13)

Remaining 25 Partial from v3 addressed in one run: Daily 3 wiring
(F026 range on cards, F027 pool consumed by orchestrator, F037 Why-gate,
F049 per-platform orchestrator + API, F090 placeholder seeding removed,
F091 brief guard + migration 0009 PostgreSQL trigger, F039/F101 on-write +
backfill embeddings with daily cron), workers/crons (F044 fingerprint
refresh, F069 own-comment, F077 external comment with provider-cost ledger,
F144 profile-analysis queue), media/vision (F013/F040 visual execution,
F058 baseline batch beyond uploads, F059 OCR/actions/scenes, F064 carousel
video children without upload_id), platforms/marketplace (F048 scope-gated
Threads/LinkedIn/Pinterest insights + completeness matrix, F036 reviewer
self-service auth + Stripe Connect), data/calibration (F045 derived
segments, F073 second-model recheck, F083 seed import tooling + LLM
extraction, F085 trend calibration + weekly cron, F119 cohort prior
compute/seed + weekly cron, F121 blind corpus import/runner).
Re-audit: **137 Fully / 6 Partial / 0 Missing / 1 Blocked (F033)**.
Remaining Partial are logic-complete, awaiting client/data/external input:
F045 platform retention source, F048 Snapchat product confirmation + live
scope approvals, F083 ~50/niche seed content, F085 >=8 linked outcomes,
F119 >=20 consenting creators or seeded aggregate, F121 approved 200-pair
corpus + votes. Tests: **528 passed / 0 failed / 5 skipped**. OpenAPI:
516 paths / 559 operations. Migration 0009.
