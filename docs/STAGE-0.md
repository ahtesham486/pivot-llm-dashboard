# Stage 0 â€” current backend closure

Status: IMPLEMENTED for the seven shared-foundation backend contracts. The broader
Stage 0â€“2 check pass includes 83 focused checks and 44 real PostgreSQL/Redis checks.
The local API and regular worker are running, and the real queued local-speech job
passed. Provider-quality certification, labelled acceptance data and frontend/production
acceptance remain separate; no quality proof or consent was fabricated.
See ENGINE-PROGRESS.md and docs/STAGE-2.md for the current runtime and scope.

## Earlier implementation and validation notes (historical)

# Stage 0 shared engine foundations

Updated 7 November 2026. Scope: F135, F136, F137, F139, F140, F138, F118.

## Delivery and acceptance

Stage 0 adds backend controls and connects them to existing generation, acquisition,
job execution, uploads, deletion, and learning provenance. These features are code
complete for acceptance review, not certified production-ready. No real provider
benchmark results, empirical accuracy, invoices, consent grants, or platform
permissions were fabricated or installed. Existing environment model routes remain
compatible and are not described as benchmark-certified.

Local Docker PostgreSQL and Redis are running. After a local backup, migration
0004 was applied successfully. All 18 Stage 0 checks also passed against real
PostgreSQL in random disposable schemas. Two additional real Redis/ARQ tests
verified failed-enqueue recovery and running-job cancellation using unique queues
and isolated abort markers. Providers were stubbed; no live paid calls were made.
No production deployment or production migration is claimed.
The frontend remains on its existing Firebase adapters; this stage delivers the
custom APIs for later frontend integration, not completed Flutter screen wiring.

## Contracts reviewed before implementation

The Creator Intelligence Roadmap defines the seven contracts below. The Complete
Project Scope security rules additionally require ownership, untrusted-input
boundaries, deletion propagation and workflow recovery. The planner specification
requires cached analysis reuse and slot-safe retries; those existing rules remain.

| Feature | Required behavior | Delivered integration |
|---|---|---|
| F135 | Replaceable workload adapters and quality checks before changing routes | Analysis, vision, classification, brief, writing, memory, embeddings, transcription and acquisition routes. Administrator-recorded measured benchmark counts are evaluated against explicitly supplied acceptance criteria. Every configured primary/fallback must have live accepted evidence. Expired, revoked or deleted proof blocks the route. Existing provider adapters consume the selected identifiers. |
| F136 | Structured outputs, source validation, input boundaries and validated fallback | Existing evidence/schema validators remain inside repair. Inputs use a JSON envelope; external text cannot create message roles or executable actions. Every fallback passes the same validation. Nonfinite measurements, nonfinite embeddings and unsupported output sizes are rejected. Model, prompt, adapter, route and schema provenance are recorded. |
| F137 | Durable queues, bounded retries, cancellation, idempotency and tenant isolation | Existing database outbox and per-user worker lock are retained. Recovery reads bounded pages. Automatic/crash recovery attempts are capped; manual retries have a separate three-attempt cap. Shared job APIs expose status, cancellation and retry. Legacy job creation honors Idempotency-Key before quota charging. Queued work rechecks consent, current flags and frozen account identity. |
| F139 | Versioned consent, deletion, expiry and provenance | Separate processing and optional collective-learning decisions. Current policy required once configured; explicit withdrawal blocks processing even after policy updates. Durable opaque asset-cleanup tasks survive account deletion and retry disk failures. Upload deletion clears linked private derivatives; unsaved draft checkpoints expire; saved drafts are preserved. Local pool sources are scrubbed/revoked on withdrawal or deletion. |
| F140 | Versioned platform rules and explicit activation controls | Administrator policies have references, expiry, optimistic version checks, feature switches and required numerical-rule dependencies. Unresolved experimental controls default off. Generic configuration writes cannot bypass protected provider, policy, pool or cost-receipt endpoints. Job admission snapshots remain frozen; execution rechecks current authorization. |
| F138 | Cost, latency, coverage and shared-cost allocation | Numeric usage captures LLM tokens, reported provider costs, acquisition items, upload bytes and processed media seconds. Own/admin APIs expose period and account filters, p50/p95 and missing-price coverage. Shared costs use referenced fractional allocations that sum to one and replay safely. Unknown prices remain unknown; truncated samples cannot claim an all-in total. No Daily 3 supply is reduced to hide cost. |
| F118 | Learning provenance captured from the first interaction | Transactional events capture jobs, frozen briefs, generated sets, versions, actions, publication matches, frozen-baseline references, outcomes and consent snapshots. Actual display has a separate idempotent frontend receipt. Capture is creator-domain scoped and does not activate pooled ranking. Evidence/principle identifiers are retained where present, not invented for unproven content. |

## API sequence for frontend integration

All paths below are relative to `/api/v1`. Use normal bearer authentication for
creator routes. Admin screens should use an authorized administrator bearer token;
do not ship the server bootstrap admin key or provider credentials in Flutter.

### Administrator configuration

1. `GET /admin/foundations/adapters` reads adapter configuration and route records
   without credentials. Use the existing configuration read API for policy versions.
2. `PUT /admin/foundations/consent-policy` publishes actual approved notices and a
   document reference. Coordinate activation with frontend consent screens.
3. `PUT /admin/foundations/platform-policies/instagram` supplies an approval
   reference, timezone-aware expiry, rules, switches and required rule dependencies.
4. `POST /admin/foundations/benchmarks/{user_id}` records measured evaluation counts
   and the actual dataset/protocol references. This endpoint evaluates the declared
   counts; it does not run a provider evaluation or independently certify the dataset.
5. `GET /admin/foundations/benchmarks/{user_id}` lists evaluation receipts.
6. `PUT /admin/foundations/routes/{workload}` selects a primary/fallback route using
   live accepted benchmark IDs and the current expected configuration version.
7. `POST /admin/foundations/benchmarks/{benchmark_id}/revoke` immediately invalidates
   that proof. Use a durable administrator-controlled benchmark owner; deleting its
   record also invalidates routes referencing the evidence rather than silently
   switching to an unapproved model.

Numerical criteria and benchmark references must be real approved values. Templates
are not approvals. Placeholder values are rejected. The existing detailed performance
and learning policy APIs remain the authority for their typed numerical contracts;
the platform-policy registry does not replace them.

### Creator consent and feature availability

1. `GET /privacy/consent` reads current notices and effective purpose decisions.
2. `POST /privacy/consent` records `purpose`, `policy_version` and `granted`.
   Repeating the current identical decision reuses its receipt. Processing and
   collective learning are separate decisions. A changed policy requires review.
3. `GET /privacy/consent/history` reads the owned decision history with pagination.
4. `GET /engine/platform-policy` reads active policy controls. An expired policy
   produces an explicit refresh-required error.

For compatibility, installations without a published consent policy retain existing
processing behavior. This is a legacy compatibility state, not fabricated explicit
consent. Collective contribution still requires a current explicit grant.

### Jobs and recovery

- Existing initiation APIs return a job ID. Use a stable `Idempotency-Key` for a
  request retry and a new key for a genuinely new operation. Legacy initiation
  endpoints also honor the header, while retaining compatibility without it.
- `GET /jobs` lists owned jobs with a cursor; `GET /jobs/{job_id}` reads status,
  steps, warnings, cost totals and redacted result data.
- `POST /jobs/{job_id}/cancel` uses the existing authoritative cancellation flow.
  Already-started external work may still have a charge; cancellation does not undo
  provider work or imply a zero cost.
- `POST /jobs/{job_id}/retry` retries a failed job without replacing completed
  steps. Supply Idempotency-Key for replay-safe retry requests. A new deliberate
  manual retry needs a new key. Each step has three automatic attempts; at most three manual retries are shared
  across the job, with each extra attempt allocated only to the retried step; uncertain acquisitions retain
  their provider reconciliation guard.
- Changed account identity, withdrawn consent and disabled policies produce explicit
  failures rather than new provider work under stale assumptions.

### Usage and shared costs

- `GET /operations/usage?days=7&account_id=...` reads owned usage. Omit account_id
  to include the user's whole observed ledger, including pre-connection records.
- `GET /admin/foundations/usage` supports optional user/account filters.
- `POST /admin/foundations/cost-allocations` records an actual referenced shared,
  storage, infrastructure or media cost, with unique users and fractions totaling one.
  Reusing request_key with changed input returns a conflict and cannot double-charge
  the same allocation receipt. This is cost recording, not payment processing.
- Prices, queue time, provider retry charges and infrastructure invoices are not
  inferred. Coverage and truncation are explicit. Older unobserved traffic cannot
  be reconstructed from new telemetry.

### Deletion and expiry

- `DELETE /uploads/{upload_id}` deletes an owned upload and linked private
  derivatives. The response states whether physical disk cleanup remains pending.
- Existing `DELETE /me` removes the account and owned records, clears linked
  identity caches, and durably queues local asset deletion. Active work must first
  be cancelled. Meta deletion/deauthorization reuse the durable asset-cleanup path.
- `POST /privacy/cleanup-expired` runs owned expiry cleanup; the worker also runs
  scheduled cleanup. Saved drafts are retained; unsaved draft checkpoints expire.
- `GET /admin/foundations/deletion-queue` shows pending cleanup counts without file
  paths or creator content. `POST /admin/foundations/deletion-queue/retry` retries a
  bounded batch. Failed physical deletions remain queued instead of disappearing.
- Local cohort contributors require current consent. Withdrawal/deletion revokes
  serving and scrubs retained private source observations in historical pool records.
  Issued factual reports are not rewritten on ordinary source expiry; account
  deletion removes that account's private reports.

### Learning event capture

- `GET /daily3` now includes daily_set_id for a generated set.
- After cards actually render, send `POST /learning/displays` with daily_set_id and
  a stable request_key. A generation job completing is not a display or publication.
- `GET /learning/events` returns owned content-free provenance with pagination.
  Records commit with their underlying entities, so rollback removes both.
- Pooled ranking, experiments and cross-product learning are not enabled by capture.

## Files and verification

- API contracts: `app/schemas/foundations.py`, `app/api/foundations.py`.
- Shared controls and events: `foundation_controls.py`, `foundation_events.py`.
- Cleanup implementation: `app/services/privacy.py`.
- Migration: `0004_stage_zero.py` adds the durable cleanup table and account-scoped
  event index. The local database is at revision 0004 after backup. For another environment,
  apply `alembic upgrade head` after backup and readiness checks.
- Focused checks: `tests/test_foundations.py` plus the existing affected LLM,
  acquisition, security, API, upload, metrics, memory and Daily 3 workflow checks.
- Delivery: regenerated OpenAPI, main Postman collection and feature-to-API map.

The stage remains IMPLEMENTED_PENDING_VALIDATION for reviewed provider quality
evidence, wider lifecycle acceptance and a frontend-to-backend walkthrough. Local
infrastructure recovery, cancellation and migration checks have passed. Do not treat fixture tests as live
model accuracy certification or a production rollout.

## Verification result

62 focused checks passed, including 18 Stage 0 cases and affected Daily 3 workflows.
Ruff is clean and mypy passes across 111 source files. The API and Postman inventories
match at 208 operations with no template gaps. The wider engine still has 93 response
contract gaps outside this stage. The 18 PostgreSQL checks repeat the Stage 0 cases on the real database engine;
the two Redis/ARQ checks exercise real queue execution with stubbed providers.
Full-suite, provider-quality and production acceptance remain separate.

## Current local runtime

Backend API: http://127.0.0.1:8000. Swagger: http://127.0.0.1:8000/docs.
Readiness returned HTTP 200 after migration. PostgreSQL and Redis are running.
The ordinary background worker was not started, avoiding execution of old queued
jobs or automatic deliveries with real provider credentials. Only the isolated
queue workers described above ran. Review pending work and automatic-delivery
settings before starting the regular worker for an end-to-end demo.
