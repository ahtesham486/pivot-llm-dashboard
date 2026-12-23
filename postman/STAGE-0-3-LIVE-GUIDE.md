# Pivot Stage 0–3 Live API Guide

## Import these files

- `Pivot-Engine.postman_collection.json`
- `Pivot-Production-Template.postman_environment.json`

The production environment now uses:

```text
https://pivot-api.duckdns.org
```

## Stage 0 — Shared foundations

These controls run behind every workflow: provider/model adapters, schema and evidence validation, durable jobs, retries and idempotency, tenant isolation, consent/provenance, feature flags, cost/latency ledger and learning-event capture. They are not normally called as customer-facing requests.

## Stage 1 — Instagram connection and capture

Use folders **01 Authentication and User Management**, **02 Creator Onboarding**, **03 Social Account Integration**, and **04 Content Acquisition**.

Flow:

1. Register/login and save `access_token`.
2. Save creator profile, interests and goals.
3. Start `POST /api/v1/auth/connect` with `earnovalab` and open the returned `authorization_url` in a browser. Do not build the OAuth URL manually.
4. Meta redirects to `https://pivot-api.duckdns.org/api/v1/instagram/callback`.
5. Claim `session_id`, then inspect the Instagram account.
6. Start sync/acquisition. Owner onboarding is configured for the newest 50 posts.

## Stage 2 — Content understanding

Use folder **05 Content Analysis**. Jobs run in the background; capture `job_id`, poll status, then read results. Current video scope is transcript-based; static images and carousel ordering remain explicit in the response.

## Stage 3 — Creator identity and intelligence

Use folders **06 Creator Intelligence**, **07 Influencer and Trend Intelligence**, **08 Recommendation Engine**, and **09 Idea Development and Iteration**.

Flow:

1. Save/confirm Creator DNA and constraints.
2. Add 1–3 leader usernames; leader collection is limited to 3 non-pinned reels per leader.
3. Start leader scrape/analyze jobs and poll them.
4. Generate Daily 3 ideas using owner evidence, leader evidence and available trend evidence.
5. Fetch idea versions, edit or regenerate with idempotency, and keep the selected version.

## Not part of this Stage 0–3 handoff

30-day planning, Pre-Post review, publication matching and performance learning are later workflow branches in the canonical collection and should be tested after the Stage 0–3 flow is stable.

## Important Postman notes

- Set `access_token` after login/session claim.
- Run OAuth from the fresh URL returned by `/auth/connect`.
- Poll background jobs before reading results.
- Never share exported environments containing tokens or secrets.
