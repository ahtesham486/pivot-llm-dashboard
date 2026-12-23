# Codex instructions — Pivot LLM, single-batch optimization (Dec 4, 2026)

## What this is

A complete replacement copy of the Pivot repo
(`https://github.com/ahtesham486/Pivot-llm-model.git`, HEAD `dc570b3`),
with the Dec 4 failure fixed: Daily-3 `engine_idea` calls that burned
tokens, logged only `success=False`, retried up to 18 times per lane,
held the per-user lock for the whole step, and showed progress 10
then 100 with nothing in between. **One batch only — apply all of it,
then run the tests below in order. Do not split it into batches.**

## How to apply

1. Back up the current repo, then **replace the whole repo with this
   copy** (`cp -r` over it, or unzip at the repo root). There are no
   patch files to apply by hand — this copy IS the fix.
2. **Do not copy any `.env` over.** Use the repo's existing `.env`,
   updated with the values in § Env below. `.env.example` in this copy
   shows the correct values. No keys are in this zip.
3. Keep `git` history in the real repo (this copy has no `.git`).

## What changed, file by file

- `app/services/llm.py` — the core fix. `log()` now records real USD
  cost (price table), `finish_reason`, prompt/completion/total tokens,
  latency, content length + last-300-char tail, and the error
  (HTTP status + provider body) on the structlog line AND the DB row.
  `request()` no longer retries non-retriable 4xx (bad key, unknown
  model) and keeps their status/body. `generate()`: temperature 0 for
  JSON tasks (skipped for gpt-5/6 + o-series reasoning models),
  per-task `max_completion_tokens`, at most **1 repair + 1 fallback**
  (was 1 initial + 2 repairs per model × 2 models = 6 calls), compact
  repair (failures + last 300 chars only — the full broken output is
  no longer re-sent), explicit `output_truncated` error when
  `finish_reason=length`. Evidence is compacted for `engine_idea` /
  `engine_candidates`. Model list is capped at primary + 1 fallback.
- `app/services/llm_pricing.py` — **new**. USD price table (Dec 2026
  list prices) + per-task output caps (engine_idea 12000, audit 8000,
  subject_audit 3000, memory 2000, everything else 8000). Unknown
  models log `cost=None` rather than a made-up price.
- `app/services/llm_payload.py` — new `compact_evidence_payload()`:
  caption ≤500, transcript ≤800, topic ≤200, metrics kept to 8 keys,
  observations/facts to 5 items. Ids, qualification, pattern_guard and
  metric values stay verbatim; the original payload is untouched.
- `app/services/orchestrator.py` — `daily()` retries a lane **twice**,
  not three times (attempts 2 and 3 were byte-identical).
  `LLM_INVALID_OUTPUT` is no longer retried at this level:
  `generate()` already returns the deterministic fallback idea inside.
  `daily()` now reports real progress stages (see below).
- `app/services/pipeline.py` — `Pipeline` / `EngineOrchestrator`
  accept an optional `on_progress(progress, stage)` callback.
- `app/workers/jobs.py` — the per-user lock `worker:user:{id}` is now
  a **30 s claim lock only**, released before the long LLM/Apify work
  (was held for the whole step, TTL 1600 s). A second job for the same
  user no longer returns at once with `user_lock_busy`. Progress is
  written from a fresh session at real stages, plus a 30 s watcher
  (25→40→55→70, stage `"working"`) for steps with no stage hooks.
  Lock-busy is now an always-on warning, not debug-gated. `wake_next_job`
  and the `job_debug_timing` emit are kept.
- `app/api/engine.py` — `GET /workspace/status` `active_jobs` entries
  now include `step`, `progress`, `stage`. The job-status responses
  (`GET /analysis/{job_id}`, `GET /audits/{id}`, SSE streams) already
  return `steps` verbatim, so the new fields surface there with no
  further change.
- `app/core/config.py` + `.env.example` — defaults are now OpenAI-only:
  provider `openai`, `gpt-4.1-mini` analysis/audit, `gpt-4o-mini`
  memory/web-search/fallback. (The repo used to default to the free
  OpenRouter pool and `gpt-4o` for web search.)
- `tests/test_llm.py` — the fallback-outage test now expects the new
  budget (3 calls, was 4).
- `tests/test_llm_optimized.py` — **new**. 10 tests: pricing math,
  per-task caps, temperature rules, evidence compaction, compact
  repair (reasoning preserved, tail only), 1-repair + 1-fallback max,
  transport-error logging, and step-progress rules.

## Progress + logs design (what the user will see)

- Progress ladder for a Daily-3 job: **10 claimed → 25 evidence
  ready → 50 candidates ready → 58/67/75 per card saved → 100 done**,
  with a `stage` label (`claimed`, `evidence_ready`,
  `candidates_ready`, `card_saved`, `working`, `done`, `failed`)
  next to the number in the job status. Other steps show 10, then the
  watcher 25/40/55/70 (`working`), then 100.
- Every LLM call logs one `llm_call` structlog line with task, model,
  success, finish_reason, prompt/completion/total tokens, cost USD,
  latency, content length + tail, and error. Retries log `llm_retry`
  with reason. Lock waits log `job_lock_busy`. Progress changes log
  `job_progress`. Nothing is a silent `success=False` any more.
- Worst-case LLM calls per Daily-3 lane, `engine_idea` only: **8 chat
  calls** (2 outer attempts × (1 initial + 1 repair + 1 fallback
  initial + 1 fallback repair)), down from 18. Per full pack: 24,
  down from 54. Including the `subject_audit` screening that runs
  once per `generate()` attempt, the worst case is 16 per lane / 48
  per pack (was 36 / 108). The typical path is far lower: `generate()`
  returns the deterministic fallback idea instead of raising on
  `LLM_INVALID_OUTPUT`, so the outer loop rarely runs a second time.

## Env to use

```env
LLM_PROVIDER=openai
OPENAI_API_KEY=<the client's key, from the existing .env>
MODEL_ANALYSIS=gpt-4.1-mini
MODEL_AUDIT=gpt-4.1-mini
MODEL_MEMORY=gpt-4o-mini
MODEL_WEB_SEARCH=gpt-4o-mini
LLM_MODEL_FALLBACKS=gpt-4o-mini
LLM_TIMEOUT_SECONDS=180
```

Notes: `engine_idea` runs on `MODEL_AUDIT`; `subject_audit` runs on
`MODEL_ANALYSIS` (not memory). Apify stays the scraping route — do
not add another scraper. If the server has a DB `provider-route`
row, it overrides these env models; check it before concluding the
env change did nothing.

## Local test commands — run in this order, before deploying

```bash
python -m py_compile app/services/llm.py app/services/llm_pricing.py \
  app/services/llm_payload.py app/services/orchestrator.py \
  app/services/pipeline.py app/workers/jobs.py app/api/engine.py \
  app/core/config.py tests/test_llm.py tests/test_llm_optimized.py
ruff check app/services/llm.py app/services/llm_pricing.py \
  app/services/llm_payload.py app/services/orchestrator.py \
  app/services/pipeline.py app/workers/jobs.py app/api/engine.py \
  app/core/config.py tests/test_llm.py tests/test_llm_optimized.py
python -m pytest tests/test_llm.py tests/test_llm_optimized.py \
  tests/test_llm_payload.py -q
python -m pytest tests/ -q --ignore=tests/test_e2e.py
```

Expected: the three focused files pass except
`test_llm.py::test_repair_preserves_reasoning_and_auth`, which fails
only when HTTP(S)_PROXY env vars are set (a sandbox proxy issue, it
fails the same way on the untouched repo — see the report). Full suite
baseline on the untouched repo: 8 failed / 230 passed / 5 skipped;
the same 8 fail after this change (all pre-existing, none in the
changed code paths except the proxy one above) plus 10 new passing
tests. **Do not "fix" the 8 by changing unrelated code.**

## After deploying — live test (TINA does this on her server)

1. Deploy, then run one Daily 3: `POST /api/v1/daily3/generate`.
2. Poll `GET /api/v1/analysis/{job_id}` — progress must show
   10 → 25 → 50 → 58/67/75 → 100 with stage labels, not 10 → 100.
3. Check docker logs for `llm_call` lines: every call shows
   finish_reason, tokens, and a real USD cost (not `cost=None`).
4. Check the `llm_call` DB rows / job `cost_totals.llm_reported_usd`
   — it must be non-zero now.
5. If a call still fails, the log line now names the reason
   (validation path, `finish_reason=length`, or HTTP status + body) —
   paste that line, do not guess.

## What was deliberately NOT changed

- EngineIdea / ContentPiece validators, evidence-gating rules,
  `output_contract()` pinning, `validate_references()`, and the
  deterministic fallback idea — untouched. Failures are now visible,
  not hidden by weaker validation.
- Apify (`app/services/apify.py`) — untouched.
- No keys hardcoded anywhere; keys only via env vars.
