# Stage 3 — Creator setup and correctable identity

Delivered 2026-11-08. Scope: Instagram-first backend, with the approved transcript-only
video boundary. The nine Stage 3 contracts are integrated with generation and iteration;
they are not a replacement for frontend acceptance or a model accuracy guarantee.

## Features

| Feature | Actual delivered behavior |
|---|---|
| F023 | Creator-local day ambition and time preferences, expiring automatically on the next local day. Quick/Standard/Pro admission uses operational minimums and bounded, deduplicated creator-reported effort history. Daily 3 receives a lane-specific execution mix; standalone packages receive the preferred eligible tier. No measured completion-time or viral outcome guarantee. |
| F015 | Source-quoted sampled-post categories and exact percentage shares including unclassified posts. Human-confirmed per-source corrections preserve the model snapshot and re-count the distribution. Observed primary/secondary shares reach leader ranking and leader/trend candidate/writer context. Shares are not audience composition or performance probabilities. |
| F016 | Evidence-built fingerprint combines the available biography, sampled captions/transcripts, image-derived observations, actual cadence and available follower count. Missing audience demographics stay unknown. Screened leaders use niche overlap, observed niche share and creator-selected tier; unknown tiers expose selection needs and avoid mega-only allocation. Weak inferred labels request correction. A durable periodic refresh runs after current-account acquisition/analysis, at most once per creator-local day. |
| F078 | Source-quoted voice, tone, subjects, formats and image-supported visual identity, with limitations and model/prompt/schema provenance. Creator-confirmed optimistic-version corrections are persisted separately and consumed by generation. Inferred constraints remain suggestions and cannot silently become permanent. Transcript sources cannot verify visual identity. |
| F087 | Versioned administrator niche/subtype profiles, aliases and parent guidance. Uncertain subtype inference falls back to a parent or universal settings. Risk overlays inspect actual generated content, including multilingual model-quoted signals outside the primary niche. Invalid/cyclic policies fail validation. |
| F088 | Confirmed typed protected-subject registry and source-quoted subject inventory on generated packages and model iterations. Unconfirmed food dishes, ingredients, recipes or venues fail closed. Explicit subject-changing authorization is bound to the exact parent version; subsequent iteration creates an immutable typed derivative while retaining the original content/version. Uncertain audits require review. |
| F089 | Existing explicit confirmed constraint add/remove history is retained. Future generation/iteration consumes confirmed constraints; model-quoted conflicts prevent saving output. Temporary chips, voice/text steering and subject derivatives do not silently enter permanent profile constraints. |
| F042 | Shared product advice contract: concise professional strategist voice, concrete observation, what to keep, actionable next step and explicit uncertainty. Creator tone is a separate input for scripts/captions; confirmed tone takes priority over inferred and legacy tone. This is a prompt/behavior contract, not a calibrated subjective-quality score. |
| F107 | Profile discovery audit distinguishes provider fields, creator-supplied snapshots, genuinely empty values and unavailable data. Current account/provider scoping prevents cross-identity reuse. Native observation timestamp is the actual profile fetch time. Missing fields remain gaps; no invented search rank or automated Instagram profile change. |

## API workflow

All paths below are under `/api/v1`; creator routes require bearer authentication.
Mutations marked by the shared mechanism require `Idempotency-Key` and enforce the
owning account lock. Read current versions before correction or subject changes.

1. Complete sign-in, connect Instagram, import and analyze available content.
2. `PUT /creator/profile` saves explicit onboarding/default preferences.
3. `GET/PUT /creator/day-preference` reads or chooses today's ambition and budget.
   `POST /creator/day-preference/feedback` records confirmed actual effort for an owned idea.
4. `POST /creator/identity/refresh` returns a durable job. Poll `GET /jobs/{job_id}`.
   It refreshes the real sampled niche mix when analyzed posts exist, then extracts identity.
5. Read `GET /creator/niche-mix` and optionally
   `PATCH /creator/niche-mix/corrections` with the exact current source fingerprint.
   Only source IDs in the current owned sample can be corrected; null clears a correction.
6. Read `GET /creator/identity`; use `PATCH /creator/identity` with `expected_version`
   and explicit confirmation to correct dimensions. Existing `GET /creator/dna`
   includes this correctable identity alongside its existing analytical data.
7. Read `GET /creator/niche-fingerprint`, `GET /creator/leader-relevance` and
   `GET /creator/identity-policy`. Leader identities remain hidden.
8. `PUT /creator/protected-subjects` explicitly confirms the current typed subjects.
   Use the existing confirmed constraint routes for permanent filming/subject constraints.
9. Generate content using the existing Daily 3/planner flows. Identity, day budget,
   niche policy and confirmed constraints now reach the actual writer and candidates.
   The subject/constraint audit runs before generated output is saved.
10. For an intended subject change, first authorize
    `POST /content-ideas/{idea_id}/subject-derivative`, then run existing scoped iteration.
    Authorization alone deliberately does not rewrite content. Inspect version history
    to see the applied `subject_derivative` and its unchanged original parent.
11. Review `GET /creator/discovery-audit`; optional
    `PUT /creator/discovery-fields` snapshots creator-supplied fields explicitly.

Administrator policy: `PUT /admin/identity/risk-policy` uses `expected_version`.
Read the current version through existing
`GET /admin/configuration/identity-risk-policy`. Generic configuration writes cannot
bypass the dedicated validator. Operational policies do not make statistical guarantees.

## Persistence and worker behavior

Existing owned `EngineEvent`, `CreatorProfile`, `IdeaState`, `IdeaVersion` and
`AdminConfiguration` storage holds immutable observations, correction decisions,
day preferences, subject authorizations and policy revisions. No new table or
destructive migration is required; the migration head remains `0006`.

Identity events are scoped to user, account row and provider identity. Cached identity
includes source, classification route, model candidates and schema/prompt digests.
The periodic dispatcher uses bounded ID pagination, current connection and completion
state, daily deduplication, ordinary quotas, consent and feature flags. It commits its
receipt and durable job together. No provider call is hidden inside a read-only API.

## Stage 0–2 closure fixes in this pass

- Queued generic creator feature flags are checked again when work executes.
- Direct metric and token-refresh cron work checks processing consent before provider I/O.
- Generation filters analyzed/current-identity native evidence before its row limit;
  a large metadata-only overflow cannot crowd out ready observations.
- Onboarding preserves valid current-account legacy analysis when no ingestion rows exist,
  while absent leader/trend lanes cannot become a complete onboarding result.
- Discovery retains its metadata-only call-count response contract; removals remain tied
  to complete weekly reconciliation, never an unexplained empty provider listing.
- Discovery corrections and profile timestamps now use the actual current identity/fetch.

## Verification and limits

Targeted regression selection: **150 passed**, one PostgreSQL-only case skipped in the
SQLite run. That case separately passed against PostgreSQL. A separate **67-case** run
passed against disposable PostgreSQL schemas and isolated real Redis/ARQ queues.
These selections overlap and must not be added together as unique feature coverage.
Ruff passed; mypy checked 123 application source files successfully.

Live synthetic test: HTTP API → real Redis/ARQ worker → configured classification
model → PostgreSQL identity result completed. Identity correction, day preference,
fingerprint, relevance, policy and discovery reads passed. A second configured live
subject audit identified the supplied `No face` conflict and named food subjects.
Both calls reported zero provider cost; this is not an all-in cost claim. The temporary
synthetic user was removed. No real creator content was transferred in these smokes.

API/Postman inventory: **241/241**, zero inventory gaps. Wider-engine undeclared
response-contract gaps: **72**; these remain outside the scoped Stage 3 closure.

Backend implementation is complete for the approved scope of Stages 0–3 (37 features).
This does not certify Flutter integration, real Meta permission availability, other
platforms, full video visuals, production semantic quality, multilingual recall,
calibrated confidence or protection against every possible model omission. The
source-quoted model audit has an explicit non-guarantee and fails on reported uncertainty.
Local speech remains installed/enabled; no paid speech provider was introduced.
