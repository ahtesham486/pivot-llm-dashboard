> Current engine expansion (2026-11-03): see [ENGINE-API.md](ENGINE-API.md) and [FEATURE-TRACEABILITY.md](FEATURE-TRACEABILITY.md). Earlier notes below describe the original audit service and may be superseded: custom email/password auth, strict OAuth state, request idempotency, versioning, admin and commercial APIs are now present. Live readiness is tracked separately.

# Frontend integration

Base path: `/api/v1`. Ops endpoints are `/health` and `/ready`. Interactive docs are `/docs`; the full contract is in `openapi.json`.

All authenticated requests use `Authorization: Bearer ACCESS_TOKEN`. Keep refresh tokens in secure application storage; this service returns tokens in JSON and does not set cookies. API access tokens last 15 minutes by default. Refresh tokens rotate on use, so serialize concurrent refresh attempts in your frontend.

## Integration sequence

1. **Instagram-first auth (no email/password).** `POST /auth/connect` with `{"username":"earnovalab"}` returns `{session_id, authorization_url, username}`. Open `authorization_url` in the browser; Meta OAuth is the only identity check. After consent, the callback stores one-time API tokens. Frontend should call `GET /auth/session/{session_id}` once (or follow `/connect/success?session_id=`). That returns `access_token`, `refresh_token`, `token_type`, `username`. `POST /auth/refresh` rotates refresh tokens. `GET /me` returns `{id, username, instagram_connected, instagram_username}`. Password register/login endpoints were removed on purpose — Meta OAuth is the login.
2. Authenticated `GET /instagram/connect` reconnects Instagram for an already signed-in user. `GET /instagram/account` returns a safe profile snapshot and expiry, never an Instagram access token. The username typed at `/auth/connect` must match the Instagram account that completes OAuth (`USERNAME_MISMATCH` otherwise).
3. `POST /influencers` with `{"username":"chef_example"}` returns `202 {"job_id":"uuid","status":"queued"}`. Validation of existence/public visibility happens in the worker. Poll `/analysis/{job_id}` and, when completed, refresh `GET /influencers`. Maximum three saved influencers. Delete with `/influencers/{id}`.
4. Render `GET /questionnaire/schema`, whose `questions` include ID, label, type, options and required status. Its `json_schema` contains nested audience definitions and constraints. Save with `PUT /questionnaire` using the example below. This also queues a memory update and returns `memory_job_id`.
5. `POST /audits` with `{}` returns `202 {"audit_id":"uuid","status":"queued"}`. Missing setup returns `422` with `error.details.missing`, e.g. `["questionnaire","influencers"]`. To collect the questionnaire while the first four steps execute, explicitly send `{"wait_for_questionnaire":true}`. Influencer and valid Instagram prerequisites still apply.

**7-day linked reuse (default `ANALYSIS_REUSE_DAYS=7`):** Single APIs (`/analysis/profile`, `/analysis/reels`, influencer analyze, `/deep-dive`) and full `/audits` share the same memory window. If that step completed within the last 7 days, the next linked call reuses it (no Apify/LLM repeat). After 7 days the next call refreshes from scratch. `AUDIT_GENERATION` always runs fresh. Historical runs, audit results, and user memory are **never deleted** by this window (month-end reports stay intact). Pass `{"force_refresh":true}` to bypass reuse.
6. Poll `GET /audits/{id}` every 2–5 seconds or open the authenticated stream. Each step has `status`, `progress` (0/10/100), `attempts`, and optionally a safe error code. This is step completion progress, not a predicted ETA.
7. `GET /audits/{id}/result` returns `{audit_id, audit, content_idea_ids}`. The three IDs correspond to `audit.content_ideas` in order. Results may be available while memory update is still running or if memory update failed; inspect run status separately. Pending results return `409 RESULT_NOT_READY`.
8. After reels (+ optional influencer analyze + deep-dive), call `POST /recommendations` with `{"question":"Generate 3 ready-to-shoot reels focused on …"}`. This job reuses the last-7-day analysis + questionnaire + user memory and returns **exactly 3** full ready-to-shoot pieces (title, angle, hooks, timestamped script, shots, on-screen text, audio, CTA, caption, description, big/mid/niche hashtags, timing, difficulty). Poll `GET /analysis/{job_id}` — result has `idea_ids` + `ideas`. Full audits also embed 3 ideas in `audit.content_ideas`.
9. `POST /content-ideas/{id}/feedback` with `{"status":"posted","posted_reel_url":"https://www.instagram.com/reel/ABC123/","note":"Used the second hook"}` returns a feedback ID and memory job ID. Statuses: `used`, `liked`, `disliked`, `posted`. A later audit links that reel's observed metrics to this idea.
10. `POST /content-ideas/{id}/regenerate` with `{"instruction":"Make it funnier"}` returns a job. Completion replaces the idea row (and its audit slot when the idea came from an audit). Poll `/analysis/{job_id}`.

## Questionnaire example

```json
{
  "niche": "Home cooking",
  "sub_niche": "Quick Pakistani meals",
  "category": "Food",
  "target_audience": {"age":"18–35","gender":"all","location":"Pakistan","language":"Urdu"},
  "goals": ["followers", "brand_deals"],
  "monetization_status": "Not monetized",
  "posts_per_week": 3,
  "tone": "Warm and practical",
  "camera_boundaries": "Hands and ingredients only; no face",
  "disliked_content": "Pranks",
  "competitors": ["chef_example"],
  "products_services": "Recipe ebook planned",
  "cta_preference": "follow",
  "output_language": "Roman Urdu"
}
```

Output languages: `auto`, `Urdu`, `Roman Urdu`, `Arabic`, `English`, `mixed`. Auto uses the detected captions/transcript language. Content language detection is model-based and can be uncertain with sparse text.

## Jobs and status

Every operation that calls Apify or an LLM returns a queued job, including influencer validation and recommendations. Common poll endpoint: `GET /analysis/{job_id}` returns `{id, kind, status, steps, warnings, cost_totals, result}`. `result` is null until completed. Its shape depends on job kind; audit output itself is fully modeled in OpenAPI.

| Operation | Request |
| --- | --- |
| Profile analysis | `POST /analysis/profile` |
| Reel analysis | `POST /analysis/reels` with `{"limit":10}` (1–10) |
| Influencer analysis | `POST /influencers/{id}/analyze` |
| Deep dive | `POST /deep-dive` with `{"count":3,"reel_shortcodes":[],"force_refresh":false}`; reuses reels/deep-dive from the last 7 days. Prefer `POST /analysis/reels` once first. Same shortcodes reuse prior deep-dive LLM. Caption-only reels are warnings, not failures. |
| Deep dive status | `GET /deep-dive/{id}` |
| Generate 3 content ideas | `POST /recommendations` with `{"question":"Generate 3 ready-to-shoot reels…"}`; needs questionnaire + reels (≤7 days); uses influencer/deep-dive/memory. Result: full title/hook/script/CTA/hashtags/caption/shots… |
| Optional suggestions | `POST /influencers/suggest`; feature flag off by default |
| Cancel any job | `POST /audits/{job_id}/cancel` |

Run statuses: `queued`, `running`, `waiting_questionnaire`, `completed`, `failed`, `cancelled`. A questionnaire PUT resumes waiting runs. Jobs have a maximum of three application step attempts for transient failures. Cancellation is persisted first, then requests an active ARQ abort. A provider request already accepted may still incur charges. Completed/failed runs are not cancelled retroactively. A new run is required after terminal failure; it may reuse unexpired scrape cache entries.

`GET /audits?offset=0&limit=20` lists history newest first (maximum limit 100). JSON/Markdown exports: `GET /audits/{id}/export?format=json|md`. PDF is not included.

## SSE

Use streaming `fetch`, which can send Authorization headers. Native `EventSource` cannot attach a bearer header; do not put access tokens into query strings.

```js
const response = await fetch(`${API}/api/v1/audits/${auditId}/stream`, {
  headers: { Authorization: `Bearer ${accessToken}` },
  signal: abortController.signal
});
if (!response.ok) throw await response.json();
const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
let pending = "";
while (true) {
  const {value, done} = await reader.read();
  if (done) break;
  pending += value;
  let boundary;
  while ((boundary = pending.indexOf("\n\n")) >= 0) {
    const frame = pending.slice(0, boundary);
    pending = pending.slice(boundary + 2);
    if (frame.startsWith("event: progress")) {
      const data = frame.split("\n").find(line => line.startsWith("data: "));
      if (data) renderProgress(JSON.parse(data.slice(6)));
    }
  }
}
```

Streams send current snapshots and heartbeats, end on terminal status, and are bounded to roughly four minutes. Reconnect with a current access token if the job is still active. This is snapshot delivery rather than a persistent event log; reconnecting immediately supplies the latest state. Disable proxy buffering for this route.

## Memory controls

- `GET /memory?offset=0&limit=50`: facts with IDs, source, importance and dates; no embeddings are exposed.
- `GET /memory/summary`: rolling summary.
- `PATCH /memory/{id}` with `{"content":"I am comfortable showing my face","importance":5}`: explicit corrections take precedence over subsequent model updates to the same semantic key.
- `DELETE /memory/{id}`: delete the fact and rebuild the summary immediately. Historical audits are separate records; future observations can create new facts.
- `DELETE /me`: deletes the local account and all related data by foreign-key cascade.
- `DELETE /instagram/disconnect`: removes Instagram connection and derived audit/scrape/memory data, while retaining the local account and questionnaire.

## Errors, limits and CORS

```json
{"error":{"code":"PREREQUISITES_MISSING","message":"Complete required setup before starting an audit","details":{"missing":["questionnaire","influencers"]}}}
```

Important codes: `AUTH_REQUIRED`, `INVALID_TOKEN`, `INVALID_CREDENTIALS`, `VALIDATION_ERROR`, `NOT_FOUND`, `IG_ACCOUNT_NOT_PROFESSIONAL`, `INSTAGRAM_ERROR`, `SCRAPE_ERROR`, `LLM_UNAVAILABLE`, `LLM_INVALID_OUTPUT`, `DAILY_LIMIT`, `RATE_LIMITED`, `RESOURCE_BUSY`, `QUEUE_UNAVAILABLE`, `RESULT_NOT_READY`, `CONFIGURATION_ERROR`. Tenant resources owned by someone else return 404.

Default quotas: 60 authenticated requests/minute/user, 10 auth requests/minute/IP, 3 audits/day/user and 12 other jobs/day/user. Daily windows use UTC. Questionnaire and feedback memory jobs count toward the non-audit allowance. Only the configured frontend origin receives CORS permission. Every normal response has a generated `X-Request-ID` header. All input validation errors omit submitted values to avoid exposing credentials.

## Backend gaps completion (2026-12-23)

Additive routers for the 137 dashboard-page backend gaps (TikTok, Evidence Building Loop, named features, video intelligence, Calendar events, dashboard/analytics/creation/stories/content-bank/planner v2, brand pitch gate, leads/invoices/revenue v2, notifications, password reset, legal, public landing/pricing, admin SLA/cost/acceptance, reports v2, marketplace preserve). Page-by-page status, env vars and honest limitations: `docs/BACKEND-GAPS-COMPLETION.md`. OpenAPI: 618 paths / 671 operations.
