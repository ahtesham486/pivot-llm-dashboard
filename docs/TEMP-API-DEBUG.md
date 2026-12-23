# Temporary API diagnostics

Enable only while debugging the initial creator flow. Default is off.

## Enable on the VPS

After updating the server checkout with these code changes, set this in `/opt/pivot/pivot/.env`:

```dotenv
API_DEBUG_LOGGING=true
API_DEBUG_LOG_CHUNK_CHARS=10000
```

Recreate both services to reload environment values:

```bash
cd /opt/pivot/pivot
docker compose up -d --build --no-deps api worker
docker compose logs -f api worker
```

These instructions do not deploy or push the local changes automatically.

## Read one complete flow

1. `api_debug_request`: method, endpoint, request ID, origin and redacted query parameters.
2. `api_debug_request_payload_body`: consumed JSON request data, with secrets redacted.
3. `api_debug_response_started`: HTTP status and content type, also emitted for a stream.
4. `api_debug_response`: HTTP status, duration, byte count and whether a body was returned.
5. `api_debug_response_body`: full redacted JSON response. For large bodies, combine `data` in `part` order for the same request ID. `parts` reports the total; no JSON response text is silently truncated.
6. A `202` response contains a `job_id`. Match it to worker `job_debug_started`, `job_debug_waiting`, `job_debug_result` and `job_debug_failed` events.
7. `job_debug_waiting` with `user_lock_busy` means another job for the same user is running. It is not a completed suggestion job.
8. `job_debug_result` records the committed job status and full redacted result. `job_debug_failed` records the error code, details and whether a retry is scheduled.
9. Poll `GET /api/v1/jobs/{job_id}` until completion/failure; its logged response shows exactly what that API returned to the client. A worker result does not prove the browser requested or displayed it.

The ordinary ARQ `run_step ●` line alone does not establish business success. Use the explicit status/result events.

Coverage includes auth and current user, questionnaire, onboarding, creator identity/profile, Instagram connection/import, analysis, influencers, Daily Three/recommendations, editing, source refresh, memory and job polling. Planner, commercial, billing, publishing and admin routes are not part of this temporary HTTP logging scope. Generic job polling logs the requested job response.

Passwords, access/refresh tokens, authorization headers, cookies, OAuth codes/state, authorization URLs and session-claim identifiers are redacted. Known application error codes remain readable. Only safe request metadata is logged; arbitrary headers are not dumped. Malformed JSON is described rather than dumped. Binary/download bodies and SSE contents are not logged; their response metadata is logged without buffering the stream. Actual HTTP bodies, statuses and headers are forwarded unchanged.

## Auto influencer discovery

`POST /api/v1/influencers/suggest` remains asynchronous (`202`, `job_id`, `status`). Discovery now goes directly to OpenAI web search. This endpoint no longer reads the curated catalogue, calls Apify username search or verifies each profile through Apify. Existing selected-influencer import/analysis is unchanged and can still use its existing acquisition providers.

Search-derived candidates are ranked using the existing configured LLM task. The completed result retains `result.candidates` and `result.analysis.suggestions`. Ranking cannot introduce a handle absent from the discovered pool. An empty/failed search returns empty lists with limitations/warnings rather than invented handles. Followers and privacy are unknown (`null`) when not verified; no live-profile verification is claimed. This is a deliberate source change, not a claim of verified current Instagram profile details.

## Disable before production

Set `API_DEBUG_LOGGING=false`, then recreate API and worker with the command above. This disables both HTTP and temporary worker result logs. No source removal or database migration is needed. Previously written Docker logs remain subject to the server's existing retention policy.
