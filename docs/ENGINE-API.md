# Creator engine API integration

Generated route inventory from the current FastAPI OpenAPI schema. This inventory proves routing/schema availability, not live provider readiness or completion of every roadmap contract.

The existing frontend stays separate. Use custom bearer JWT authentication; Firebase is not required. For authenticated writes that declare it, send a unique `Idempotency-Key` (8–100 characters). Reuse a key only for an identical retry. Async routes return a job ID: poll the existing job endpoint or subscribe to its SSE stream. Never send provider secrets to the frontend.

## Screenshot mapping

| Screen | Backend contract |
|---|---|
| Create account / sign in | Custom registration/login/refresh routes below |
| Connect platforms | Existing Instagram OAuth; other platforms remain later |
| Creator profile | GET/PUT creator-profile; authenticated upload for profile photo |
| Leading creators | Existing influencer management; onboarding returns count and hides identities |
| Building intelligence | onboarding/start-analysis starts durable bootstrap; onboarding exposes job steps and warnings |
| Main dashboard | dashboard aggregates onboarding, Daily 3, calendar and allowance |
| Content planner | plans, planner/slots, calendar, batch-checklist |
| Draft review | exact idea/version + transcript or private upload, followed by pre-post result |

Screenshot mapping was used after the user declined any further Instagram connection on the demo website. No frontend integration has been live-certified.

## Postman and OpenAPI

Import `postman/Pivot-Engine.postman_collection.json` (132 request templates). Set `base_url`, `access_token` and the relevant ID variables. Replace example request values before sending. Templates never execute automatically. Regenerate with `python -m scripts.export_engine_postman`; the full schema is `openapi.json`. Admin endpoints accept an authorized admin JWT.

Daily scheduled generation is opt-in via creator profile `daily_auto_generate` and `daily_delivery_time` (HH:MM). It observes creator timezone, pause and holiday settings, and uses the durable worker outbox. No email or push is sent by this scheduler.

Admin `PUT /admin/configuration/leader_catalogue` accepts versioned, validated screened accounts (username, areas, tier, country/language, Instagram source URL, reviewed_at/expires_at, screening notes). Bootstrap selects up to three fresh matches, preserving existing selections. No catalogue means no invented leaders. Monthly rotation is not automated.

Saved content exports: `GET /api/v1/content-ideas/{idea_id}/export?version=1&format=json&section=full`; markdown and brief/script/slides are supported without model calls.

Discovery: `POST /api/v1/sources/discover` starts a metadata-only scan (optional force refresh). It does not claim fresh transcription or visual analysis. `GET /api/v1/daily3/decisions` explains scored candidate selection without another model call. `GET /api/v1/admin/operations` reports bounded recent provider usage and model latency; missing costs stay unpriced.

Hook selection: `POST /api/v1/content-ideas/{idea_id}/hook-selection` with `expected_version`, `option` (0=current, 1/2=alternatives), and optional explicit `unlock`. Selecting the current hook returns a no-change error. Selecting an alternative creates an immutable version, updates the opening spoken script beat and locks the invested fields. It uses no model allowance.

Voice steering: upload owned audio/video, request `/uploads/{id}/transcription`, then submit its reviewed text as `voice_transcript` with text/chips on the idea iteration endpoint. Local CPU speech transcription is the default. Transcript review makes no visual-execution claim.

## Routes

| Method | Path | Operation |
|---|---|---|
| PUT | `/api/v1/admin/capabilities` | Set Capability |
| GET | `/api/v1/admin/configuration/{key}` | Get Configuration |
| PUT | `/api/v1/admin/configuration/{key}` | Put Configuration |
| PUT | `/api/v1/admin/entitlements` | Set Entitlement |
| POST | `/api/v1/admin/evaluation/blind` | Blind Evaluation |
| POST | `/api/v1/admin/occasions` | Create Occasion |
| GET | `/api/v1/admin/operations` | Operations |
| POST | `/api/v1/admin/trends/{evidence_id}/qualify` | Qualify Trend |
| PUT | `/api/v1/admin/users/{user_id}/role` | Set User Role |
| POST | `/api/v1/analysis/profile` | Profile |
| POST | `/api/v1/analysis/reels` | Reels |
| GET | `/api/v1/analysis/{job_id}` | Job Status |
| DELETE | `/api/v1/audience/comments/{comment_id}` | Delete Comment |
| POST | `/api/v1/audience/posts/{post_id}/classify` | Classify Comments |
| POST | `/api/v1/audience/posts/{post_id}/collect` | Collect Comments |
| POST | `/api/v1/audience/posts/{post_id}/comments` | Import Comments |
| GET | `/api/v1/audience/requests` | Requests |
| POST | `/api/v1/audience/requests/{request_id}/actions` | Request Action |
| GET | `/api/v1/audits` | List Audits |
| POST | `/api/v1/audits` | Create Audit |
| GET | `/api/v1/audits/{audit_id}` | Get Audit |
| POST | `/api/v1/audits/{audit_id}/cancel` | Cancel |
| GET | `/api/v1/audits/{audit_id}/export` | Export |
| GET | `/api/v1/audits/{audit_id}/result` | Get Result |
| GET | `/api/v1/audits/{audit_id}/stream` | Stream |
| POST | `/api/v1/auth/connect` | Connect With Username |
| POST | `/api/v1/auth/login` | Login |
| POST | `/api/v1/auth/refresh` | Refresh |
| POST | `/api/v1/auth/register` | Register |
| GET | `/api/v1/auth/session/{session_id}` | Claim Session |
| GET | `/api/v1/calendar` | Calendar |
| GET | `/api/v1/commercial/invoices` | Invoices |
| POST | `/api/v1/commercial/invoices` | Create Invoice |
| GET | `/api/v1/commercial/invoices/{invoice_id}` | Invoice |
| POST | `/api/v1/commercial/invoices/{invoice_id}/actions` | Invoice Action |
| GET | `/api/v1/commercial/leads` | Leads |
| POST | `/api/v1/commercial/leads` | Create Lead |
| POST | `/api/v1/commercial/leads/{lead_id}/campaigns` | Campaign |
| POST | `/api/v1/commercial/leads/{lead_id}/communications` | Communication |
| POST | `/api/v1/commercial/leads/{lead_id}/pitch` | Pitch |
| POST | `/api/v1/commercial/leads/{lead_id}/stage` | Stage |
| GET | `/api/v1/commercial/revenue` | Revenue |
| GET | `/api/v1/content-bank` | Bank |
| PATCH | `/api/v1/content-ideas/{idea_id}` | Edit |
| POST | `/api/v1/content-ideas/{idea_id}/actions` | Action |
| GET | `/api/v1/content-ideas/{idea_id}/export` | Export Idea |
| POST | `/api/v1/content-ideas/{idea_id}/feedback` | Feedback |
| POST | `/api/v1/content-ideas/{idea_id}/hook-selection` | Select Hook |
| POST | `/api/v1/content-ideas/{idea_id}/iterate` | Iterate |
| PUT | `/api/v1/content-ideas/{idea_id}/locks` | Locks |
| POST | `/api/v1/content-ideas/{idea_id}/merge` | Merge |
| POST | `/api/v1/content-ideas/{idea_id}/pre-post` | Draft |
| POST | `/api/v1/content-ideas/{idea_id}/pre-post/upload` | Draft Upload |
| POST | `/api/v1/content-ideas/{idea_id}/regenerate` | Regenerate |
| POST | `/api/v1/content-ideas/{idea_id}/restore` | Restore Idea |
| POST | `/api/v1/content-ideas/{idea_id}/schedule` | Schedule |
| POST | `/api/v1/content-ideas/{idea_id}/story-support` | Story Support |
| GET | `/api/v1/content-ideas/{idea_id}/versions` | Versions |
| POST | `/api/v1/creation` | Create Content |
| GET | `/api/v1/creator/dna` | Dna |
| GET | `/api/v1/creator/niche-mix` | Niche Mix |
| POST | `/api/v1/creator/niche-mix/refresh` | Refresh Niche Mix |
| GET | `/api/v1/creator/profile` | Profile |
| PUT | `/api/v1/creator/profile` | Put Profile |
| GET | `/api/v1/daily3` | Daily View |
| GET | `/api/v1/daily3/decisions` | Daily Decisions |
| POST | `/api/v1/daily3/generate` | Daily Generate |
| GET | `/api/v1/dashboard` | Dashboard |
| POST | `/api/v1/deep-dive` | Deep Dive |
| GET | `/api/v1/deep-dive/{job_id}` | Get Deep Dive |
| POST | `/api/v1/format-scoring` | Score Format |
| POST | `/api/v1/ideas/refine-original` | Refine Original |
| GET | `/api/v1/influencers` | Influencers |
| POST | `/api/v1/influencers` | Add Influencer |
| PUT | `/api/v1/influencers/selection` | Select Influencers |
| POST | `/api/v1/influencers/suggest` | Suggest |
| DELETE | `/api/v1/influencers/{influencer_id}` | Delete Influencer |
| POST | `/api/v1/influencers/{influencer_id}/analyze` | Analyze Influencer |
| GET | `/api/v1/instagram/account` | Account |
| GET | `/api/v1/instagram/callback` | Callback |
| GET | `/api/v1/instagram/connect` | Connect |
| POST | `/api/v1/instagram/data-deletion` | Deletion |
| GET | `/api/v1/instagram/data-deletion/status/{code}` | Deletion Status |
| POST | `/api/v1/instagram/deauthorize` | Deauthorize |
| DELETE | `/api/v1/instagram/disconnect` | Disconnect |
| DELETE | `/api/v1/me` | Remove Me |
| GET | `/api/v1/me` | Me |
| GET | `/api/v1/memory` | Memories |
| GET | `/api/v1/memory/summary` | Summary |
| DELETE | `/api/v1/memory/{memory_id}` | Delete Memory |
| PATCH | `/api/v1/memory/{memory_id}` | Update Memory |
| GET | `/api/v1/occasions` | Occasions |
| POST | `/api/v1/occasions/{occasion_id}/preferences` | Occasion Preference |
| GET | `/api/v1/onboarding` | Onboarding |
| POST | `/api/v1/onboarding/start-analysis` | Start Onboarding Analysis |
| GET | `/api/v1/planner/allowance` | Allowance |
| PATCH | `/api/v1/planner/slots/{slot_id}` | Patch Slot |
| POST | `/api/v1/planner/slots/{slot_id}/generate` | Generate Slot |
| GET | `/api/v1/plans` | Plans |
| POST | `/api/v1/plans` | Create Plan |
| GET | `/api/v1/plans/{plan_id}` | Plan |
| POST | `/api/v1/plans/{plan_id}/archive` | Archive Plan |
| GET | `/api/v1/plans/{plan_id}/batch` | Batch |
| POST | `/api/v1/plans/{plan_id}/extend` | Extend Plan |
| POST | `/api/v1/plans/{plan_id}/generate` | Generate Plan |
| GET | `/api/v1/pre-post/{review_id}` | Draft Result |
| POST | `/api/v1/publications` | Record Publication |
| POST | `/api/v1/publications/{publication_id}/observations` | Record Observation |
| GET | `/api/v1/publishing/capabilities` | Capabilities |
| POST | `/api/v1/publishing/ideas/{idea_id}/approve` | Approve |
| GET | `/api/v1/publishing/jobs` | Jobs |
| GET | `/api/v1/publishing/jobs/{job_id}` | Job |
| POST | `/api/v1/publishing/jobs/{job_id}/cancel` | Cancel |
| GET | `/api/v1/questionnaire` | Get Questionnaire |
| PUT | `/api/v1/questionnaire` | Put Questionnaire |
| GET | `/api/v1/questionnaire/schema` | Questionnaire Schema |
| POST | `/api/v1/recommendations` | Recommendations |
| POST | `/api/v1/reports/{kind}` | Issue Report |
| GET | `/api/v1/series` | Series List |
| POST | `/api/v1/series` | Create Series |
| POST | `/api/v1/series/episodes/{episode_id}/actions` | Episode Action |
| POST | `/api/v1/sources/discover` | Discover Sources |
| GET | `/api/v1/steering-chips` | Chips |
| POST | `/api/v1/steering-preferences` | Steering Preference |
| GET | `/api/v1/steering-preferences/suggestions` | Steering Suggestions |
| GET | `/api/v1/trends` | Trends |
| POST | `/api/v1/trends/refresh` | Refresh Trends |
| POST | `/api/v1/uploads` | Upload |
| GET | `/api/v1/uploads/{upload_id}` | Uploaded File |
| POST | `/api/v1/uploads/{upload_id}/transcription` | Transcribe Upload |
| GET | `/health` | Health |
| GET | `/ready` | Ready |
