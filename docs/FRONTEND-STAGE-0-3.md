> Current flow: the original four-step onboarding is restored and connected to the custom API. Dashboard, What to Post, Content Bank, AI Creation, Analytics and Settings now embed connected tools; a separate Engine workspace is no longer required. See [the complete walkthrough](WEB-STAGE-0-3-WALKTHROUGH.md) for the current screen-by-screen flow and all 37 feature locations. Earlier restoration notes below are historical.

> Design restoration (2026-11-08): Sign-in now opens the original DashboardView with all twelve original navigation sections and page layouts. The connected Stage 0–3 workflows remain accessible using **Engine workspace**, with a return-to-dashboard button. Original pages still using sample/local data carry an explicit design-preview notice; restoring navigation does not establish backend acceptance for those pages. Background-job behavior is retained.

# Pivot local web — Stages 0–3 and existing Daily 3

The Flutter entry point now uses the custom engine API instead of Firebase.
The existing sign-in branding is retained. A matching responsive workspace exposes
only the requested stages plus the existing Daily 3/package editing workflow.
Older commercial, calendar and later-stage mock screens are not linked from this shell.

## Start and test

From the backend workspace in PowerShell:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-local-web.ps1
```

The execution-policy option applies to this one launch, not the machine policy.
Docker Desktop must be installed. The launcher starts Docker Desktop when needed,
waits for PostgreSQL/Redis and applies the existing migrations without resetting volumes.
It configures the canonical return origin, starts the callback-only
gateway/tunnel, preserves running creator work, restarts the host API/worker with
the current environment, builds Flutter, and starts the local-only SPA server.
`-SkipBuild` reuses the existing build. `-NoTunnel` runs local testing without
opening a new public callback tunnel.

- Web: **http://127.0.0.1:3000**
- API documentation: **http://127.0.0.1:8000/docs**
- Health: **http://127.0.0.1:8000/ready**
- Exact current Meta redirect: **`.local/callback-url.txt`**

Use the canonical `127.0.0.1` origin. Navigation to `localhost:3000` redirects to
it so the same-tab session survives OAuth. Access/refresh credentials use browser
session storage, survive page reloads and are cleared on sign-out. They are not
placed in URL query parameters. Token refresh shares one in-flight request and
preserves a mutation's idempotency key/body; uncertain network failures are not
silently retried as a new provider operation.

## User flow

1. Create an account or sign in. New local accounts acknowledge the displayed
   `local-development-v1` notice. This does not fabricate processing or collective
   learning consent. Passwords must satisfy the engine's 12-character minimum.
2. Review published processing notices under **Privacy & activity**, if configured.
   Processing and optional collective learning remain separate decisions.
3. Choose **Connect Instagram → Connect / reconnect with Instagram**. This opens
   the signed Meta OAuth URL for the authenticated Pivot account. Typing an
   Instagram username never counts as a connection.
4. After authorization, the public callback gateway forwards to the local API;
   the API returns to `/connect/success` or `/connect/error` on the canonical web
   origin. The SPA serves those routes and the app checks the real connection.
   OAuth errors display their actual reason and offer a fresh connection attempt.
5. In **Creator setup**, save the profile, creative brief and up to three real
   leading-creator usernames. Profile edits preserve the existing timezone.
6. Analysis is non-blocking: the accepted-job notice lets you continue setup immediately.
   Use **Continue to dashboard** or the sidebar to open Overview. Its active jobs refresh
   every 10 seconds; details open only when requested. Closing details does not cancel work.
   Inspect imported posts and sync state. Use per-post admission, retry analysis,
   content understanding and caption extraction where appropriate. Full analysis
   is capped at the newest 50; overflow and missing media remain visible.
7. Review **Content understanding** for local speech, uploads, ordered carousel
   review and contrasting deep analysis. External model analysis requires an
   explicit checkbox; transcript evidence never verifies video visuals.
8. Review/correct **Creator DNA**, niche assignments, confirmed constraints,
   protected subjects and discovery fields. Current versions/fingerprints are
   carried by the correction forms; stale decisions receive an actionable conflict.
9. Set today's ambition/time, then open **Daily 3**. Inspect job progress and the
   actual own/leader/trend cards. Missing qualified supply stays blocked rather
   than being replaced with an unsupported recommendation. A display receipt is
   sent after cards render, separately from generation.
10. Open a saved package to read exact versions, manually edit fields, select hooks,
    set locks, direct iterations, authorize a typed subject derivative or restore
    a prior version. A new subject authorization does not silently rewrite content;
    apply a subsequent directed iteration and inspect its immutable version.
11. Prepare an exact-version publication intent, record a real publication and
    inspect matching, corrections, frozen baselines and D7/D28 observations.
    Missing/immature outcomes remain explicit rather than reconstructed.

## Feature-to-screen coverage

Engine-applied controls do not need arbitrary customer switches. The table states
where their behavior can be inspected or managed; it does not turn a successful
screen rendering into provider-quality certification.

| Stage | Feature | Frontend surface / integration |
|---|---|---|
| 0 | F135 | Engineering: registered adapters, actual benchmark receipts, qualified model/provider routes and revocation. |
| 0 | F136 | Shared input contracts, explicit confirmation, source-aware result/limitations views and visible API/schema errors. Provider outputs remain server-validated. |
| 0 | F137 | Accepted background actions close their submission dialog immediately; Overview and Privacy & activity provide auto-refreshing active-job status, pagination, cancellation/retry and failure details. Stable mutation keys survive token refresh. |
| 0 | F139 | Separate consent controls/history, temporary upload expiry/deletion, cleanup and explicit destructive account deletion. Account isolation remains server-enforced. |
| 0 | F140 | Active platform rules; administrator versioned policy/feature-switch form and references. No experimental control is silently enabled. |
| 0 | F138 | Creator/admin usage, cost coverage and latency; administrator referenced shared-cost allocation form. Missing prices remain unknown. |
| 0 | F118 | Actual rendered Daily 3 display receipt and owned learning-event provenance. Existing backend event capture remains automatic. |
| 1 | F048 | Real Instagram OAuth connection/reconnection and six-platform capability registry with the other platforms explicitly unavailable. |
| 1 | F051 | Imported source/availability/analysis state, authorized upload and ordered visual review, metadata-only/missing-media limitations. |
| 1 | F053 | Connection status, fresh OAuth reconnect, sync/job errors and explicit newest-50/overflow admission. |
| 1 | F049 | Connected-identity audit/DNA, niche profile and today's identity-bound Daily 3. Session changes clear the workspace; the backend checks ownership. |
| 1 | F056 | Measurement definitions, source evidence, maturity and limitations in post, analysis and outcome views. |
| 1 | F050 | Automatic OAuth-triggered import, sync progress, paginated posts and separate 90-day baseline views. |
| 1 | F057 | Pre-connection, rolling, growth and first-eight-week reference panels. |
| 1 | F052 | Manual sync, automatic discovery preferences, overlap/high-water/reconciliation evidence and durable jobs. |
| 1 | F054 | Removed/restored state, changed-caption extraction and administrator explicit revision migration. |
| 1 | F055 | Metrics refresh actions and independently readable counters/outcomes; no video re-analysis is presented as necessary. |
| 1 | F117 | Frozen publication baseline and current early/D7/D28 observations, including maturity/coverage gaps. |
| 1 | F115 | Saved content, immutable original/version history, original-idea refinement and origin-aware publication records/corrections. |
| 1 | F114 | Exact-version match intent, match proposal/confirmation and corrected attribution. Ambiguous proposals stay explicit. |
| 2 | F021 | Post evidence/admission inspector, metadata-overflow labels and ordinary versus deep actions. |
| 2 | F059 | Local speech capability/transcription, structured transcript/image observations and explicit video-visual boundary. |
| 2 | F060 | Observed timestamps, exact quotation-based results and silent/untimed/multilingual limitations in completed job results. |
| 2 | F067 | Owned static-image upload and structured image review. |
| 2 | F064 | Ordered carousel upload IDs, expected count/positions and full-sequence review. |
| 2 | F066 | Explicit missing-child/gap state and server cache/repost provenance in review results; no originality verification claim. |
| 2 | F068 | Engineering: real gold-revision imports, evaluation/drift receipts, migration and speech policy; user-facing retry/errors. |
| 2 | F061 | Contrasting-example deep analysis with bounded count and honest insufficient-sample results. |
| 3 | F023 | Creator-local ambition/time form, actual effort feedback from an owned package and readable execution policy. |
| 3 | F015 | Observed category shares, refresh and per-source correction against the current fingerprint. |
| 3 | F016 | Evidence-built fingerprint, correction-needed states, screened leader relevance and creator-selected tier. |
| 3 | F078 | Correctable source-grounded identity, confirmed dimensions and refresh through actual jobs. |
| 3 | F087 | Read effective niche/risk policy; administrator validated subtype/parent/overlay policy. |
| 3 | F088 | Explicit typed protected subjects, version-bound subject-changing authorization and applied immutable derivative. Conflicts are visible. |
| 3 | F089 | Confirmed permanent constraints versus clearly version-scoped iteration text/chips/voice transcript. |
| 3 | F042 | Actual server advice and rationale rendered separately from creator scripts/captions; no client mock strategist response. |
| 3 | F107 | Native/creator-supplied/empty/unavailable discovery fields, source timestamps, gaps and explicit supplied-field snapshot. |

## Administrator setup

Engineering controls require an administrator bearer session; a normal creator
cannot grant themselves administrator access through the web. Never put the server
bootstrap admin key or provider credentials in Dart defines or browser storage.

For an explicitly selected **development** account, after creating it through the UI:

```powershell
.venv\Scripts\python.exe -m scripts.local_frontend_admin your-local-email@example.com
```

Sign in again or reload to refresh `/me` roles. The helper rejects non-development
environments and never creates an account or changes provider secrets.

Engineering forms support approved notices, versioned policies, measured benchmark
counts, routing evidence, gold sets and actual cost allocation. Flexible policy/gold
values use structured JSON where the server contract deliberately accepts arbitrary
structured data. Do not invent benchmark counts, approval references or gold labels.

## Meta dashboard action still required

The local environment and callback gateway are configured. The Meta app dashboard
requires the owner's login, so its saved redirect allowlist has **not** been changed
or verified by this integration task.

Open app **2207167003507449** in Meta for Developers, locate its Instagram OAuth
redirect configuration and add the exact current URL from `.local/callback-url.txt`.
Use the full HTTPS path ending `/api/v1/instagram/callback`, without changing its
case, path or slash. Then start a **fresh** connection from the local web app.
Do not paste Meta app secrets into the frontend.

The development tunnel forwards only that callback route to port 8001. `/ready`,
API docs and account/auth operations remain private on local port 8000. The
temporary tunnel hostname may change when its SSH process reconnects, restarts or the free service rotates it; update
the Meta allowlist again when that happens. Cloudflare provisioning timed out in
this session, so the functioning launcher uses the tested localhost.run fallback.

## Verification boundaries

Frontend validation: 11 focused tests passed. It includes session/refresh, input confirmation, structured
editing, signup payload, timezone preservation, responsive navigation and dialog
lifecycle tests, plus a production web build and real local API/browser checks.
Backend recheck: 77 Stage 0–3/workflow/security/callback checks plus two trusted-error/CORS checks passed. Nineteen scoped authenticated HTTP reads and exact signed OAuth redirect construction passed on synthetic data; no provider acquisition/model call was made by those reads. Synthetic UI fixtures are private
temporary test data, not real Instagram connection or generation evidence.

Real owner OAuth permission grant, account-specific acquisition and all 37 features
with live data require the owner's Meta allowlist/login and available evidence.
No full live-provider acceptance, production deployment, later-stage development
or complete frontend visual redesign is claimed.

Docker recovery in this run preserved the invalid IPC runtime directory as a sibling backup; database volumes were not reset. The reversible reparse-point recovery was preferred after automatic review rejected socket deletion.

Final runtime verification: web, API readiness, OAuth SPA route and exact-origin CORS passed. The regular worker health check passed. A real HTTP upload → Redis/ARQ → cached local Whisper transcription completed after the cold Docker recovery; its temporary account/assets were cleaned up. Browser sign-in, profile persistence, Daily 3 fixture rendering, manual edit to version 2 with original version 1 retained, responsive navigation and admin controls were verified. The synthetic UI account, temporary admin role and fixture packages were removed; the delivered browser tab is signed out.

Preview (synthetic UI verification, not real Instagram/performance evidence):

![Local dashboard with background jobs](screenshots/stage03-local-dashboard.png)

If a free-tunnel hostname rotates, rerun `scripts/start-local-web.ps1 -SkipBuild` to select the latest logged URL and reload the API environment, then update the Meta allowlist. The current URL is always `.local/callback-url.txt`; no permanent third-party domain is claimed.
