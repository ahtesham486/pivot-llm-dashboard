> Current engine expansion (2026-11-03): see [ENGINE-API.md](ENGINE-API.md) and [FEATURE-TRACEABILITY.md](FEATURE-TRACEABILITY.md). Earlier notes below describe the original audit service and may be superseded: custom email/password auth, strict OAuth state, request idempotency, versioning, admin and commercial APIs are now present. Live readiness is tracked separately.

# Validation performed

## Engine validation — 2026-11-03

- Docker Desktop recovered without resetting data volumes; API/worker, PostgreSQL and Redis run locally. A PostgreSQL dump was retained under ignored `.local/backups/` before applying migration 0003. Migration drift check passed.
- Live Meta identity verified the existing encrypted `earnovalab` authorization. No new consent or publishing occurred. Temporary callback-host availability is a separate concern.
- `handlytech` selection and analysis completed through the worker: 10 sourced Reels, 10 validated breakdowns, no acquisition warnings. Prior influencer rows were preserved inactive.
- Actual upload → queued worker → local faster-whisper → authenticated transcript result passed using known synthetic speech. The decoded WAV matched the expected text. Shared model/upload volumes survive image replacement; speech inference runs locally.
- Real OpenRouter draft review passed for an entirely invented notes-organizing brief: five grounded elements (hook, premise, talking points, payoff, CTA). This is distinct from reviewing a creator's uploaded recording. Automatic approval review initially rejected the saved-script transfer. After the user explicitly approved it, the actual queued saved-script review completed and authenticated retrieval returned 200 with five grounded elements. The first live attempt exposed hook script-beat compatibility; the corrected attempt passed. The test draft copied the assigned script, not an actual creator recording.
- Latest full PostgreSQL regression: 102 passed, one opt-in infrastructure skip. Final niche/DNA wiring passed its five targeted tests separately. Hook selection passed after its invested-lock sequencing correction. Test schemas are random and isolated from public creator data.
- Real pgvector/Redis/ARQ integration passed separately, using isolated Redis database 15. Ruff application/test checks and mypy (71 source files) passed before the last validation-only assertions.
- Apify power-of-two memory validation, durable accepted-run reuse, explicit model reasoning disablement, strict source coverage, draft quote/element validation, immutable restore, leader selection and user-edit concurrency have regression coverage.

- A live 30-day flexible plan has 30 slots: 24 evergreen and six future trend reservations. Real Reel, carousel and static generation completed. Exactly three generation credits were charged and zero reservations remained; repeating the identical Reel request returned the same job ID. The first failed Reel run released its reservation. Carousel repaired an unsupported numeric rationale before saving. Future trend slots are reservations, not qualified/generated content.
- Multi-niche sampling now has grounded exact-source labels, deterministic percentages (including unknowns), cache reuse and ownership isolation. Five PostgreSQL/pure tests passed. A real model probe using synthetic tech/food/empty posts passed with shares totaling 100%. This does not certify classification accuracy on a labelled production corpus.
- Runtime images contain PyAV 18.1.0; local speech also uses safe decoded PCM arrays to avoid redundant media decoding.

These checks do not certify all 144 roadmap contracts. Trend qualification, mature D7/D28 performance learning, Reignite, semantic novelty/calibration and several commercial/reporting flows still require implementation and acceptance testing. No real publishing, payment transfer or outreach delivery was performed. Frontend compatibility remains mapped from screenshots, not a certified integrated deployment.

## Local deployment follow-up

Docker startup was repaired by preserving/replacing stale runtime socket directories. PostgreSQL and Redis are now running; the API readiness endpoint returns 200, and `alembic check` reports no schema drift. The real pgvector + Redis/ARQ integration test passed against a separate test database and Redis database 15 after correcting the vector comparator mapping. Local Windows connection URLs use `127.0.0.1` to avoid IPv6 localhost ambiguity.

Frontend-free OAuth and the callback-only gateway tests were added: the mocked suite now has 20 passing tests. The public HTTPS gateway was checked: `/docs` returns 404, and `/api/v1/instagram/callback` reaches the backend and rejects missing OAuth state with 400 as expected. Apify/OpenRouter credentials passed read-only checks; real Instagram OAuth still requires registering the redirect in Meta and user consent.

Workspace validation on 2026-10-26:

| Check | Result |
| --- | --- |
| `pytest -q` | **18 passed, 1 skipped** |
| `ruff check .` | Passed |
| `mypy app` | Passed, 32 source files |
| `python -m scripts.export_openapi` | Generated checked-in contract |
| `alembic upgrade head --sql` | Passed; frozen schema SQL in `migration-preview.sql` |
| `docker compose config --quiet` | Passed |
| Real PostgreSQL/pgvector + Redis/ARQ test | Skipped locally: Docker engine unavailable |
| Real Instagram OAuth / token refresh | Not exercised; HTTP calls mocked |
| Paid Apify actors | Not executed; SDK fake tested, real public input schema fetched |
| Live OpenRouter model | Not called; mocked structured generation/repair tested |

Local interpreter: Python 3.13.7 on Windows. Docker and CI target Python 3.12. Windows asyncio could not create its local socket pair inside the sandbox; tests passed outside the sandbox with local loopback access. The tests make no live provider calls.

Coverage includes deterministic metrics and missing counts, normalized transcript/CDN filtering, Apify cache hits and cost parameters, private profile rejection, Instagram token exchange/professional account validation, signed callback verification and derived-data deletion, one-time OAuth state, JWT refresh rotation, input redaction, tenant isolation, account cascade deletion, rate limiting, queue recovery, cancellation, user memory edits/summary rebuild, OpenRouter reasoning continuity/authentication during repair, and the full seven-step audit with questionnaire pause/resume and partial influencer failure.

CI is configured to apply and check migrations, run real pgvector retrieval and a real Redis/ARQ job, then verify the exported OpenAPI has no drift. That CI workflow has not been run from this workspace; it requires pushing the repository to a GitHub remote.

One SDK deprecation warning is emitted by Apify Client 2.x's `apify-shared` dependency. See `DECISIONS.md` before migrating to Client 3.x.

## Creator engine expansion validation — 2026-11-03

- Full mocked suite: **61 passed, 1 skipped**. The skipped test needs actual PostgreSQL/Redis.
- Ruff checks pass; 105 scoped Python files formatted. Mypy checks 66 application files.
- OpenAPI and 124 Postman request templates regenerated from current routes.
- Frozen migration 0003 defines 32 engine tables; `alembic upgrade head --sql` succeeded offline. No database migration was applied.
- Configured OpenRouter model: one synthetic 128-token-cap JSON inference returned HTTP 200 and the expected JSON. This is connectivity/schema evidence, not creator-content quality certification.
- OpenRouter and Apify credential read checks returned HTTP 200. Paid Apify actors and live Meta publication were not exercised.
- Docker Desktop backend logs show a startup crash initializing `dockerInference`; bounded daemon request times out. A reversible socket backup move failed at OS access; no reset, volume removal or database data changes performed.
- Tests cover exact saved-version draft review and invented quote rejection, original-preserving planner replacement/failure, allowance retry charging, immutable report facts, source-lane Daily 3/cached retries/selection explanations, creator-local delivery/DST/deduplication, curated leader matching/expiry, disconnect capability revocation, leader redaction, and metadata discovery/removal/empty-list safety.

See FEATURE-TRACEABILITY.md for unfinished contracts. Passing these checks does not certify all 144 roadmap features.
