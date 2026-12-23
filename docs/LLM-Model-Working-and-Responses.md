# LLM Model Working and Responses

**Instagram Creator Audit Platform — API Brief**  
**Product:** Pivot LLM Model · Creator Intelligence Backend  
**Audience:** Product, engineering, and Meta / partner review  
**Scope:** Complete Postman collection APIs, analysis pipeline, influencer intelligence, and three ready-to-shoot content ideas

---

## 1. Executive summary

This backend helps Instagram creators (Business / Creator accounts) connect via Meta Instagram Login, analyze their own profile and reels, study competitor influencers (profile + reels + transcripts + comments), run a deep dive and full audit, then generate **exactly three ready-to-shoot content ideas** grounded in evidence and durable user memory.

| Layer | Role |
| --- | --- |
| **Meta Instagram Login + Graph** | OAuth login, long-lived token, connected creator `/me` profile |
| **Apify scrapers** | Public influencer/creator reels, captions, transcripts, comments, engagement counts |
| **Deterministic metrics** | Views/likes/comments stats, cadence, correlations, best/worst reel |
| **OpenRouter LLM** | Per-reel breakdowns, themes, hooks, deep dive, audit, 3 content pieces |
| **PostgreSQL + Redis + ARQ** | Persistence, 7-day analysis reuse, async jobs |

**Important:** Reels, comments, and transcripts for analysis come from **Apify**, not Meta Insights. Meta is used for authentication and the connected account’s basic profile.

---

## 2. Recommended Postman flow

1. Health / Ready  
2. Auth Connect → browser OAuth → Claim session (JWT)  
3. Instagram Account  
4. Add influencer → Analyze influencer  
5. Save questionnaire  
6. Analyze my profile / reels → Deep dive (optional)  
7. Start audit **or** Recommendations (3 content ideas)  
8. Feedback / regenerate / memory

Auth header after claim: `Authorization: Bearer {{access_token}}`  
Poll pattern: `GET /api/v1/analysis/{{job_id}}` until `status=completed`.

**7-day reuse (`ANALYSIS_REUSE_DAYS=7`):** profile / reels / influencer / deep-dive / audit intermediate steps reuse prior completed work. History and user memory are **never deleted** by this window. Use `force_refresh: true` to rescrape.

---

## 3. How influencer analysis works

**API:** `POST /api/v1/influencers/{influencer_id}/analyze`  
**Job kind:** `influencer` · step `INFLUENCERS`

### 3.1 Data collected (Apify)

| Area | Fields used in analysis |
| --- | --- |
| **Profile** | `username`, `name`, `biography`, `followers`, `following`, `external_url`, `is_private` |
| **Each reel** | `shortcode`, `url`, `title`, `caption`, `timestamp`, `duration`, `play_count` / views, `likes_count`, `comments_count`, `shares_count` (optional/paid), `hashtags`, `mentions`, `music`, `coauthors`, `tagged_users`, `transcript` |
| **Comments** | `comments_count`, `first_comment`, `latest_comments[]` with `text` + `likes_count` (sample of recent comments) |

### 3.2 Deterministic metrics (no LLM)

Computed on the reel sample: average/median views, likes, comments; engagement % of views and of followers; best/worst reel; posting interval; observed posts/week; duration–views correlation; top hashtags/music; caption length; hook text snippets (first line of transcript or caption).

### 3.3 LLM comparison output (`result.comparison`)

| Block | Meaning |
| --- | --- |
| `detected_language` | Language inferred from captions/transcripts |
| `reel_breakdowns[]` | Per reel: title, views/likes/comments, `transcript_available`, ranked position, **hook**, **script_summary**, **cta**, **why_it_ranked** — each with evidence citations |
| `themes` | Recurring content themes |
| `hook_patterns` | Opening patterns that correlate with performance |
| `formats` | Formats (long-form, micro-framework, consultation, etc.) |
| `strengths` / `weaknesses` | What works / what fails, evidence-backed |
| `recommendations` | Actionable improvements for this influencer style |
| `limitations` | Missing shares, caption-only reels, sample size, etc. |

### 3.4 Completed job envelope (example shape)

```json
{
  "id": "5c66eb78-9d9f-4ed6-80a3-226e223f2c49",
  "kind": "influencer",
  "status": "completed",
  "steps": { "INFLUENCERS": { "status": "completed", "attempts": 1, "progress": 100 } },
  "warnings": [],
  "cost_totals": { "llm_tokens": 88097, "unpriced_calls": 0, "llm_reported_usd": 0.0 },
  "result": {
    "creator": {},
    "comparison": { "...themes, formats, strengths, weaknesses, hook_patterns, recommendations, reel_breakdowns..." },
    "influencers": [{ "profile": {}, "reels": [], "metrics": {} }]
  }
}
```

### 3.5 Example — profile, metrics, comments (Hormozi sample)

**Profile (`influencers[0].profile`)**

| Field | Example |
| --- | --- |
| name / username | Alex Hormozi / `hormozi` |
| followers | ~5.1M |
| biography | Founder Acquisition.com… free scaling roadmap |
| external_url | acquisition.com roadmap link |

**Per-reel raw payload highlights**

- URL, shortcode, title, caption, duration, timestamp  
- `play_count` / likes / comments / shares (shares may be null)  
- Full **transcript** when available  
- `first_comment` + `latest_comments[]` (`text`, `likes_count`)  
- Music, hashtags, mentions, coauthors, paid partnership flags  

**Comments in analysis:** treated as CTA response signals and audience reaction evidence — e.g. many “WIN” / “MAP” keyword replies on CTA reels vs empty `latest_comments` on weak reels (e.g. 0 comments on lowest-ranked clip). Combined with caption CTA and transcript CTA for consistency checks (mismatch flagged as a weakness).

**Deterministic metrics example**

| Metric | Sample value |
| --- | --- |
| reels_count | 10 |
| views average / median | ~146k / ~169k |
| likes average / median | ~3.8k / ~2.6k |
| comments average / median | ~88 / ~64 |
| best_reel / worst_reel | `De-oMWlBV0a` / `De678_WjJDy` |
| duration_views_correlation | ~0.56 |
| observed_posts_per_week | ~44 (sample window) |

### 3.6 Example — LLM `comparison` blocks

**Themes** (evidence-cited): business scaling, personal finance from adversity, leadership frameworks, sales systems, mindset, pivot vs persist, tax/legal for founders, AI adaptation, recruiting models, truth-telling as differentiation.

**Formats:** long-form mentorship (15+ min), short philosophical monologue (~90s), consultation call clips (2–5 min), micro-frameworks (30–60s), event/seminar clips, compressed consultation + tool pitch.

**Hook patterns that win vs lose:** personal narrative / named struggle (top performer); bold philosophical claim; high-stakes dollar urgency; decision-framework questions. Abstract metaphor without concrete application underperformed.

**Per-reel `reel_breakdowns[]` fields**

| Field | Purpose |
| --- | --- |
| `rank_in_sample` | 1 = best in this scrape |
| `title`, `shortcode`, `views`, `likes`, `comments`, `shares`, `duration_seconds` | Ranking inputs |
| `transcript_available` | Whether script analysis used audio text |
| `hook` | Opening pattern + evidence quote |
| `script_summary` | Beat-by-beat arc (hook → body → payoff → CTA) |
| `cta` | Caption/transcript call-to-action (or “none”) |
| `why_it_ranked` | Why this reel placed where it did vs sample averages |
| `description` | Caption text |

**Strengths / weaknesses / recommendations** are always evidence-backed (shortcodes, metrics, caption/transcript quotes). **Limitations** call out missing shares, sample size, observational correlations, and transcript-only (no visual hook verification).

---

## 4. How creator analysis works

| API | What it does |
| --- | --- |
| `POST /analysis/profile` | Graph `/me` + optional Apify enrichment → profile metrics |
| `POST /analysis/reels` | Scrape creator reels + transcripts + comments → metrics + LLM reel breakdowns |
| `POST /deep-dive` | Reuses ≤7-day reels; deep hook / structure / pacing / CTA / improvements per selected reel |
| `POST /audits` | Full pipeline: PROFILE → REELS → INFLUENCERS → DEEP_DIVE → QUESTIONNAIRE → AUDIT_GENERATION → MEMORY |

Audit result includes summary scores, strengths/weaknesses, 30-day plan, influencer insights, **and three `content_ideas`**.

---

## 5. Three content ideas — how you get everything

### Primary API (Postman: Recommendations)

`POST /api/v1/recommendations`

```json
{
  "question": "Generate 3 ready-to-shoot reels focused on free AI tools for Pakistani students"
}
```

**Prerequisites:** questionnaire + creator reels analysis within 7 days. Prefer influencer analyze + deep dive already done for richer transfer.

**Poll:** `GET /api/v1/analysis/{job_id}`

**Completed `result` shape:**

```json
{
  "language": "English",
  "idea_ids": ["uuid-1", "uuid-2", "uuid-3"],
  "ideas": [
    { "id": "uuid-1", "position": 0, "data": { /* ContentPiece */ } }
  ],
  "limitations": []
}
```

### Each of the 3 ContentPieces includes (full field brief)

| Field | What you get |
| --- | --- |
| `title` | Working title of the reel (shoot-ready naming) |
| `description` | Internal summary of the piece concept |
| `angle` | Strategic positioning vs audience / niche |
| `why_it_will_work` | Reasoning grounded in prior reel performance, influencer patterns, questionnaire, memory |
| `hook` | Primary spoken opening (first ~0–3 seconds) |
| `alternative_hooks` | Exactly **two** alternate openings to A/B test |
| `script[]` | Ordered beats with timing: **hook (0–3s)** → body beats → payoff → **cta** |
| `cta` | Spoken and/or on-screen call to action (comment keyword, link-in-bio, etc.) |
| `shot_list` | Camera / B-roll / screen-recording directions |
| `on_screen_text` | Overlay lines synced to beats |
| `audio_music_suggestion` | Original audio vs track guidance |
| `caption` | Full Instagram caption ready to paste |
| `hashtags` | Grouped **big** / **mid** / **niche** plus short reasoning |
| `best_posting_time_suggestion` | Experiment-oriented timing (not claimed as proven optimal) |
| `estimated_duration_seconds` | Target length |
| `difficulty` | `easy` / `medium` / `hard` |
| `references` | Citations to shortcodes, metrics, questionnaire answers, memory facts |

**How ideas are grounded**

1. Creator reels analysis (hooks, CTAs, formats that worked for *you*)  
2. Influencer comparison (transferable patterns — not copycat scripts)  
3. Deep dive (structure / pacing) when available  
4. Questionnaire (niche, audience, goals, camera limits, CTA preference, language)  
5. Durable memory (liked/used/posted feedback, corrections)

Also available inside **`GET /audits/{id}/result`** → `audit.content_ideas[0..2]` with matching `content_idea_ids`.

**Related APIs**

- `POST /content-ideas/{id}/feedback` — liked / used / posted → writes durable memory  
- `POST /content-ideas/{id}/regenerate` — rewrite **one** idea with an instruction; returns updated ContentPiece  

---

## 6. Complete API catalog (Postman collection)

### 0. Ops

| Method | Path | Feature |
| --- | --- | --- |
| GET | `/health` | Liveness |
| GET | `/ready` | Readiness (DB/Redis) |

### 1. Auth (Instagram OAuth)

| Method | Path | Feature / response |
| --- | --- | --- |
| POST | `/api/v1/auth/connect` | `{session_id, authorization_url, username}` — open URL in browser |
| GET | `/api/v1/auth/session/{session_id}` | One-time claim → `{access_token, refresh_token, token_type, username}` |
| POST | `/api/v1/auth/refresh` | Rotate refresh token |
| GET | `/api/v1/me` | `{id, username, instagram_connected, instagram_username}` |

### 2. Instagram

| Method | Path | Feature |
| --- | --- | --- |
| GET | `/api/v1/instagram/account` | Safe profile snapshot + token expiry (never returns IG token) |
| GET | `/api/v1/instagram/connect` | Reconnect OAuth while already logged in |
| DELETE | `/api/v1/instagram/disconnect` | Purge IG-derived data |

*(Also implemented for Meta compliance: deauthorize + data-deletion signed callbacks.)*

### 3. Influencers

| Method | Path | Feature |
| --- | --- | --- |
| GET | `/api/v1/influencers` | List saved influencers (max 3) |
| POST | `/api/v1/influencers` | Add by username → job validates public profile |
| POST | `/api/v1/influencers/{id}/analyze` | Full profile + reels + comments + LLM comparison |
| DELETE | `/api/v1/influencers/{id}` | Remove saved influencer |
| GET | `/api/v1/analysis/{job_id}` | Poll any analysis job |

### 4. Questionnaire

| Method | Path | Feature |
| --- | --- | --- |
| GET | `/api/v1/questionnaire/schema` | Form schema for UI |
| GET | `/api/v1/questionnaire` | Saved answers |
| PUT | `/api/v1/questionnaire` | Save niche, audience, goals, camera boundaries, CTA preference, output language → queues memory update |

### 5. Analysis building blocks

| Method | Path | Feature |
| --- | --- | --- |
| POST | `/api/v1/analysis/profile` | Creator profile analysis job |
| POST | `/api/v1/analysis/reels` | Creator reels (limit 1–10) + transcripts + LLM breakdowns |
| POST | `/api/v1/deep-dive` | Deep structural analysis of selected reels |
| GET | `/api/v1/analysis/{job_id}` | Unified poll |

### 6. Audit (main pipeline)

| Method | Path | Feature |
| --- | --- | --- |
| POST | `/api/v1/audits` | Start 7-step audit; optional `wait_for_questionnaire`, `force_refresh` |
| GET | `/api/v1/audits` | History |
| GET | `/api/v1/audits/{id}` | Step progress + warnings + costs |
| GET | `/api/v1/audits/{id}/result` | Full audit JSON + 3 content idea IDs |
| GET | `/api/v1/audits/{id}/export?format=json\|md` | Export |
| POST | `/api/v1/audits/{id}/cancel` | Cancel |
| GET | `/api/v1/audits/{id}/stream` | Authenticated SSE progress |

### 7. Content ideas & memory

| Method | Path | Feature |
| --- | --- | --- |
| POST | `/api/v1/recommendations` | **Generate 3 full ContentPieces** from analysis + memory |
| GET | `/api/v1/analysis/{job_id}` | Poll recommendations result |
| POST | `/api/v1/content-ideas/{id}/feedback` | Feedback → memory |
| POST | `/api/v1/content-ideas/{id}/regenerate` | Rewrite one idea |
| GET | `/api/v1/memory` | List durable facts |
| GET | `/api/v1/memory/summary` | Rolling summary |
| PATCH | `/api/v1/memory/{id}` | Correct a fact |
| DELETE | `/api/v1/memory/{id}` | Delete fact + rebuild summary |

---

## 7. Job response envelope (all async APIs)

```json
{
  "id": "uuid",
  "kind": "influencer | reels | deep_dive | audit | recommendations | ...",
  "status": "queued | running | completed | failed | cancelled | waiting_questionnaire",
  "steps": { "STEP_NAME": { "status": "completed", "attempts": 1, "progress": 100 } },
  "warnings": [],
  "cost_totals": {
    "llm_tokens": 0,
    "unpriced_calls": 0,
    "llm_reported_usd": 0.0
  },
  "result": null
}
```

When `status` is `completed`, `result` holds the kind-specific payload (influencer comparison, content ideas, audit context, etc.).

---

## 8. LLM model working model

1. **Scrape / Graph** — fetch structured observations  
2. **Normalize** — strip CDN noise; empty transcripts → caption-only mode  
3. **Metrics** — deterministic stats for ranking evidence  
4. **Prompt + schema** — task-specific prompt (`analysis`, `deep_dive`, `audit`, `recommendations`, `memory`, `regenerate`) with strict JSON schema  
5. **OpenRouter generation** — validated against Pydantic models; repair loop if invalid  
6. **Persist** — `audit_runs`, `reels`, `content_ideas`, `user_memories`, cost rows  
7. **Reuse** — within 7 days, skip repeat Apify/LLM for the same step unless `force_refresh`

Models are configured via env (`MODEL_ANALYSIS`, `MODEL_AUDIT`, `MODEL_MEMORY`). Embeddings for memory retrieval are optional (`EMBEDDINGS_ENABLED`).

---

## 9. Meta vs Apify (clarity for reviewers)

| Capability | Provider |
| --- | --- |
| Login / token refresh / connected `/me` profile | **Meta** |
| Public influencer profile scrape | **Apify** |
| Reels metadata, transcripts, comments samples | **Apify** |
| Insights API / publishing / messaging | **Not used** |

Meta scopes in use: `instagram_business_basic` (insights scope optional flag, default off).

---

## 10. Limits & quality notes

- Max **3** saved influencers; typically **≤10** reels per analyze  
- Shares may be `null` without paid Apify shares add-on  
- Missing transcripts → caption-only analysis with explicit limitations  
- Daily quotas: audits and non-audit jobs (UTC)  
- Evidence-first: LLM claims must cite shortcodes, metrics, questionnaire, or memory  

---

## 11. Document control

| Item | Value |
| --- | --- |
| Title | LLM Model Working and Responses |
| System | Instagram Creator Audit API (Pivot LLM Model) |
| Sources | Postman collection, OpenAPI/docs, live influencer analyze payloads |
| Output | PDF brief for stakeholders |

*End of brief.*
