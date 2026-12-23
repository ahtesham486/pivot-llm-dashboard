# Stage 1 — Instagram connection and data capture

Delivery scope: backend/API implementation for the approved Instagram-first launch.
F048–F057, F114, F115 and F117 are implemented in this scope. Other platform
integrations remain deferred; the six-entry registry does not claim six working
integrations. Transcript-based Reel understanding remains the approved video scope.
No feature in another stage is promoted by this delivery.

## Delivered contracts

| Feature | Functional delivery |
|---|---|
| F048 | Six-platform capability registry with Instagram supported and the other five explicitly deferred. Independent account/provider-bound evidence for identity, media and available counters; unsupported permissions remain unproven. OAuth queues initial acquisition and reconnect catch-up, subject to consent and feature gates. |
| F051 | Authorized native owner listing, ordered native image/carousel acquisition through the existing asset pipeline, permitted transcript acquisition, explicit missing/mixed-asset and metadata-only results. No video-visual claims. |
| F053 | Expired/revoked tokens require reconnect; provider GET retries remain bounded. Three consecutive sync failures require reconnect. Full analysis admits the newest 50 new posts per scan; additional posts retain metadata and unknown origin. |
| F049 | Instagram evidence, cached analysis, niche snapshots, DNA and Daily 3 retrieval are scoped to the connected provider identity. Daily histories now have an identity-specific unique constraint, preserving both histories when accounts change on the same day. Saved standalone packages remain owned by their creator. |
| F056 | Versioned counter/rate definitions, explicit platform/format/scope, same-age references, source provenance and null missing/zero-denominator rates. Self-assessed or lexical scores are not calibrated confidence. |
| F050 | Automatic OAuth-triggered ingestion and durable per-post analysis jobs for the newest 50 across supported formats. A separate 90-day metadata baseline retains source IDs and coverage. Bounded pagination reports incomplete coverage instead of inventing history. |
| F057 | Immutable pre-connection observation and first-eight-week reference; separately updated rolling 90-day and observed follower-stock growth references. Historical lifetime counters are never labelled historical D7 observations. |
| F052 | Automatic daily discovery, independent pause API, 72-hour overlap, monotonic success-only high-water mark and weekly 30-day reconciliation. Recovery dispatches durable jobs; Daily 3's existing discovery path now dispatches per-post analysis. |
| F054 | Removal disables source eligibility; restoration restores availability. Caption hashes/versions and deterministic hashtags/mentions refresh immediately. Changed admitted captions enqueue grounded topic/hook/CTA extraction without retranscribing or reanalyzing video. Old semantic findings are labelled stale and excluded from aggregate observations. Administrator-only revision migrations preserve previous analysis receipts. |
| F055 | Existing metric-only scheduler: 1h/6h/24h, daily through D28, weekly weeks 5–12 and monthly months 4–12. Expiry, removal and provider-identity guards apply. Capture is idempotent and missed age windows are not backfilled. |
| F117 | Actual observed outcomes, frozen same-account/same-format D7/D28 references, maturity windows, missing-metric exclusions, and existing qualified-learning consumption. Provider access and real mature evidence are required for positive personal-performance claims. |
| F115 | Five origin classes, exact immutable saved versions and creator refinement lineage. Historical/unidentified content remains unknown; refinement is not a Daily 3 win. |
| F114 | Seven-day version candidates, deterministic text similarity, pending one-post confirmation, inference threshold/margin, explicit ambiguity, creator confirmation/correction and immutable attribution history. Similarity is explicitly not a probability. |

## API workflow

1. Authenticate and connect Instagram using the existing signed OAuth flow.
2. `GET /api/v1/platforms` and `GET /api/v1/instagram/account` expose connection/capability state.
3. OAuth creates an `instagram_sync` job automatically. Inspect `GET /api/v1/jobs/{job_id}` and `GET /api/v1/instagram/sync`.
4. `POST /api/v1/instagram/sync` requests bootstrap/discovery/reconnect explicitly. `PUT /api/v1/instagram/sync-preferences` controls automatic discovery.
5. `GET /api/v1/instagram/posts` returns current-account content with cursor pagination, availability, analysis state and job IDs.
6. `POST /api/v1/instagram/posts/{post_id}/analyze` requests an explicit bounded retry. `POST /api/v1/instagram/posts/{post_id}/extract-caption` refreshes caption semantics independently.
7. `GET /api/v1/instagram/baselines` exposes the four separate baseline references. Existing DNA, metric-definition, publication and outcome APIs consume the scoped records.
8. `POST /api/v1/publications/match-intents` records the exact intended idea/version before publication. `POST /api/v1/publications/{publication_id}/match` proposes or confirms a match. Existing confirmed attribution PATCH handles corrections.
9. `POST /api/v1/admin/instagram/{user_id}/analysis-migrations` admits an explicit new revision for current active admitted content; authorization is mandatory.

Caption extraction validates every topic quote, hook and CTA against the exact
caption. It uses the shared classification adapter, schema repair/fallback and
usage ledger. All new initiation APIs return the existing durable job contract.

## Persistence and validation

- Migration 0005: account sync states and ingested posts, with account/user cascades.
- Migration 0006: provider-specific Daily 3 uniqueness. Existing unscoped histories
  receive an unverified marker, never a guessed account identity. Downgrade refuses
  to collapse distinct histories. Both migrations applied locally after a database backup.
- 73 affected offline tests passed. These are targeted behavior checks, not 73 features.
- 12 Stage 1 tests passed on real PostgreSQL in disposable schemas; two real
  Redis/ARQ recovery/cancellation tests passed in isolated namespaces with stubbed providers.
- Earlier 18 Stage 0 PostgreSQL checks also passed during this task.
- Current API/Postman inventory: 228/228; wider engine response-schema gaps: 77.
- Seventeen affected OAuth/API/native-media checks passed after adding explicit
  response contracts to the existing Stage 1 surfaces.

## Operational boundaries

No paid provider calls, real publishing, fabricated permissions or production
deployment occurred. Provider responses in this validation were controlled fixtures.
The API and regular worker are now running locally after Stage 2 verification. No
old pending creator jobs or scheduled publications existed at startup. A real queued
synthetic local-speech job completed successfully. The existing Flutter
frontend is not newly wired to these APIs by this backend delivery.

Provider permission failures, absent media, missing metrics, insufficient history,
and unqualified learning evidence are supported response states, not fabricated
success. Other five platform adapters, live provider-quality acceptance and frontend
end-to-end acceptance are not certified by the implemented Instagram backend status.
