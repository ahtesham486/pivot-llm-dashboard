# Backend Gaps Completion — 23 December 2026

Branch: `backend-gaps-complete` (from Pivot main `e6d7ad9`).
Source audit: 137 backend gaps across 15 dashboard pages + 6 missing pages
(`Pivot-All-Pages-Backend-Gaps-2026-12-23.md`) and the client decisions of
22–23 Dec 2026. Scope was backend only: every API the current UI needs is
ready; the frontend developer wires the UI. All changes are additive —
existing endpoints, models and tests are preserved. No new tables, so no
new migration: new state uses the existing tenant-scoped
`completion_records` / `admin_completion_records` tables and existing
commercial models (`BrandLead`, `Campaign`, `Invoice`).

OpenAPI: **618 paths / 671 operations** (was 516 / 559), regenerated with
`python -m scripts.export_openapi`.

Status key: **done** = implemented + tested here; **env-gated** =
implemented, live behaviour needs credentials in server `.env`;
**external-blocked** = cannot be demonstrated without real
accounts/data/approvals, honest unavailable state returned, never fabricated.

## Page-by-page status

| Page | Status | What landed (all under `/api/v1`) |
|---|---|---|
| Dashboard | done | `GET /dashboard/v2` aggregate: numbers, Pivot Score (transparent formula or honest unavailable + reason), invoices summary from the real invoices table, trends, reports, sync freshness (15-min target, stale flag), job status, niche-mismatch surface, objective default `both` |
| What to Post | done | `POST /daily3/validate-lanes` (exactly one per lane, filler/duplicate detection), `POST /daily3/objective-ranking` (followers/engagement/both actually re-ranks, signals kept separate), Evidence Loop (below), named features (below); objective affinity fix in existing `format_scores` so grow/engage/both change winner + score |
| Stories | done | `POST /stories/v2/generate` (feedback/instruction, objective, platform incl. TikTok, per-day quota with honest 429), `POST /stories/{id}/schedule` (calendar event), `POST /stories/{id}/outcome` (learning loop), `GET /stories/streak` (rule defined in response) |
| Analytics | done | `GET /analytics/summary?from=&to=&platform=` (counts, best content, daily time-series, empty-state explanation with last-post date, score/confidence, platform provenance), `GET /analytics/export.csv`; comments spec below |
| Intelligence | done + external-blocked parts | Named features `POST /features/inside-the-post`, `/why-it-flopped` (metrics/baseline only, `causal_claim: false`), `/before-you-post`, `/improve-my-idea`; `POST /video-intelligence/combine` (timestamped transcript, keyframes, OCR separated spoken/subtitle/creator_text/caption, hook/structure/pacing/CTA, combined audio+visual findings, no retention claim without retention data), `POST /video-intelligence/carousel` (no slide drop-off claim), `GET /video-intelligence/acceptance-corpus` (14 formats + expected checks), `POST /video-intelligence/acceptance/evaluate`; comments-in-context below; SLA below. Real-media demonstration on client content is external-blocked (needs real posts + provider keys) |
| Trends | done | `GET /trends/enriched` (title/author/platform/url/thumbnail, missing = null + `missing_fields`, evidence-quality label); existing `GET /trends` items gained additive identity fields; `GET /leaders/coverage-target` + `GET /admin/leader-corpus-target` (10–15 per subcategory, up to 50 posts/leader, honest counts/gap) |
| Brand Deals | done (preserve + gate) | `GET /brands/board` aggregate by currency; pitch-drafts v2 create/review (edit + approve/reject); **send gate**: unapproved/rejected → 403 `PITCH_AUTO_SEND_DISABLED`, approved → only `ready_to_send_by_user` record, `delivery=not_sent`, `sent_by_system=false`. No code path sends outreach automatically (existing `record_outreach_sent` verified record-only, locked by test). `GET /gate/upgrade-info?feature=` |
| Leads | done | `/leads/v2` CRUD on `BrandLead`, search/filter/pagination, duplicate brand+contact → 409, communications GET/POST, lead pitch-draft under the same review gate |
| Content Bank | done | `POST /content-bank/manual`, `GET /content-bank/v2` (source filter daily3/week_plan/manual/archived, sort, search, pagination, merges existing ideas + manual), `POST /content-bank/bulk` (archive/schedule/delete; schedule creates calendar event), `POST /content-bank/{id}/outcome` |
| AI Creation | done | `POST /creation/v2` (type script/caption/hook/cta/carousel/reel, tone, platform incl. TikTok, objective default both, evidence refs; deterministic draft grounded only in brief/evidence, labelled draft with evidence labels + confidence — no LLM call, no fabricated stats), `GET /creation/history`, `GET /creation/{id}`, `GET /creation/quota` |
| Calendar | done | Full event CRUD `/calendar/events` (title, tz-aware starts_at, platform, type post/reminder/task, status, description, idea/story/planner-slot links, recurrence daily/weekly/monthly + count, expansion cap 100), date-range + type/platform/status filters, pagination, timezone grouping, computed states planned/due/published/missed/cancelled, overlap conflict 409 unless `force=true`, `/calendar/upcoming`, `/calendar/reminders`, `POST /calendar/events/{id}/remind` (notification record), `from-planner-slot`, `from-story`. Existing `GET /calendar` untouched |
| Planner | done | Existing `PlanInput`/`SlotPatchInput` platforms now `instagram|tiktok` (max 2, duplicates rejected, old plans valid); `POST /planner/v2/validate` (both platforms, objective, per-slot evidence label), `GET /planner/v2/single-source` (planner canonical, week-plan proposal), slot reschedule/cancel synced with calendar events |
| Invoice Tracker | done | `/invoices/v2` list filters/pagination, `GET /invoices/v2/summary` (totals/paid/outstanding/overdue/due-soon by currency), create, draft edit (issued → 409 `INVOICE_ISSUED_LOCKED`), `GET /invoices/v2/{id}/pdf`, remind = inbox record, `email_sent=false` honest |
| Revenue | done | `GET /revenue/v2?from=&to=` (paid invoices by period/source/currency), `GET /revenue/v2/forecast` (time-series + confidence; <3 months data → honest unavailable), `GET /revenue/v2/export.csv` |
| Settings | done + env-gated TikTok | TikTok below; notifications preferences/inbox/read/test; password reset (hashed single-use token, no enumeration, token never returned, SMTP env-gated delivery); `GET /platforms/registry-v2` single truth (Instagram+TikTok Release 1, YouTube/LinkedIn/X Release 2 coming soon); niche correction record + effect rule; deletion receipt; disconnect vs deletion below |
| Landing (missing page) | done | `GET /public/landing` claims with honest feature flags (gated/coming-soon labelled), `POST /public/waitlist` duplicate-safe |
| Pricing (missing page) | done + env-gated | `GET /public/pricing` from configured active plans, honest `no_plans_configured` when none; gate upgrade info above. Live Stripe checkout remains env-gated on Stripe keys (existing) |
| Admin (missing page) | done | `GET /admin/sla-report`, `/admin/failed-jobs`, `POST /admin/jobs/{id}/manual-retry`, `GET /admin/cost-report` (Approach A vs B fields, labelled estimate until measured), `/admin/acceptance-results`, `/admin/session-contract`, `/admin/leader-corpus-target`; existing admin auth reused (X-Admin-Key or admin role) |
| Marketplace (missing page) | done (preserve) | `GET /marketplace/creator-contract`, `POST /marketplace/review-requests`, `POST /marketplace/disputes`, `GET /marketplace/status-v2` (payout env-gated honest). Subsequent phase per client — preserved, not expanded |
| Reports (missing page) | done | `GET /reports/v2` list, `GET /reports/v2/{id}`, `POST /reports/v2/weekly/generate` (honest empty when no data), `GET /reports/v2/learning-loop`, `GET /reports/v2/confidence-progression` |
| Terms/Privacy (missing) | done | `GET /legal/documents` + `/{slug}` versioned (`2026-12-23.1`), `POST /legal/consent` version-linked (mismatch 409), `GET /legal/data-deletion-status` |

## Cross-cutting client rules

- **TikTok Release 1 (env-gated):** `GET /tiktok/status`,
  `POST /tiktok/connect` (OAuth authorize URL + single-use state nonce;
  missing credentials → 503 `TIKTOK_NOT_CONFIGURED` + `missing_fields`),
  `GET /tiktok/callback` (code exchange, tokens Fernet-encrypted, never in
  responses/logs), `POST /tiktok/disconnect` (platform records deleted,
  user work preserved), `POST /tiktok/sync`,
  `POST /tiktok/posts/{id}/analyze`, `GET /tiktok/account/analysis`
  (disconnected → honest 503/409; connected → queued job record with
  provenance), `GET /tiktok/scope` (Daily 3/Planner/Trends/Stories
  usability). Env: `TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET`,
  `TIKTOK_REDIRECT_URI`, `TIKTOK_API_BASE_URL`. **External-blocked:** live
  TikTok data fetch needs a real TikTok developer app, approved scopes and
  a connected account; until then sync/analysis queue honest job records
  with `data_available: false` — no fabricated posts or metrics.
- **Evidence Building Loop (done):** `POST /evidence-loop/assess` (gap
  explanation, alternatives only from supplied evidence with
  supported/directional labels, experiment plan with objective/metrics/
  meaningful result/future effect; no evidence → empty alternatives),
  experiments CRUD + outcome (baseline comparison, transparent confidence
  rule, Creator DNA note), `GET /evidence-loop/confidence` progression.
- **Comments (done):** `comment_collection_limit` default 400, hard cap
  `le=400`; balanced sampling (highly-liked + recent + stable remainder,
  creator/hidden/spam excluded, deterministic) in collection and in
  `POST /comments/sample` (401 → 422); `POST /comments/analyze-context`
  (questions/objections/frustrations/requests/demand/agreement with
  evidence counts); 90-day identifiable-comment retention enforced in
  privacy cleanup. Note: `CommentImport` schema cap stays 5000 so existing
  import callers do not break; collection + analysis are capped at 400.
- **Retention / disconnect vs deletion (done):** raw media 30 days,
  identifiable comments 90 days (now actually deleted by cleanup), draft
  reviews 30 days; Instagram disconnect deletes the 8 platform tables and
  preserves user-created ideas/plans/daily sets/drafts; TikTok disconnect
  same rule; deletion receipt endpoint reports the policy.
- **SLA / jobs (done):** targets sync p95 ≤15 min, analysis 95% <5 min,
  Daily 3 95% <3 min; worker records every finished step timing by surface
  (`record_job_timing` wired in `run_step`), p95 via nearest-rank,
  `sla_snapshot()` honest `no_data` until measured; failed-job visibility +
  manual retry record in admin. 99.5% availability needs production
  monitoring — external-blocked until deployed with an uptime monitor.
- **Video Approach A vs B (done as contract + cost fields):** Approach A
  (adaptive keyframes + transcript + OCR) is the implemented foundation;
  `/admin/cost-report` carries the A/B comparison fields labelled as
  estimate until measured costs exist. Frame-by-frame B only where it
  proves added value on the 14-format acceptance corpus.
- **Pre-existing test failures fixed:** leader suggest kept unverified
  handles hidden and warned `LEADER_NO_PUBLIC_REELS` when the reel check
  failed; now a failed check keeps the handle unverified with no warning,
  clean zero-reel still drops + warns. Code fixed, tests unchanged.

## Env vars added (`.env.example`, values empty)

`TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET`, `TIKTOK_REDIRECT_URI`,
`TIKTOK_API_BASE_URL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`,
`SMTP_USERNAME`, `SMTP_PASSWORD`. Secrets live only in server `.env`.

## Tests

New: `tests/test_backend_gaps_core.py`, `test_backend_gaps_planning.py`,
`test_backend_gaps_commercial.py`, `test_backend_gaps_fixes.py`.
Full-suite numbers are in the completion report / commit message.
