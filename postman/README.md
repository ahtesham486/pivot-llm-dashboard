# Pivot API workflows

Logout: `POST /api/v1/auth/logout` with JSON `{"refresh_token":"<current refresh token>"}`.
Returns `204 No Content`; repeating a valid-token logout is a successful no-op.
No bearer token is required. The client must then clear its access/refresh tokens
and stop authenticated polling/streams. Only the supplied refresh token is revoked;
other sessions and Instagram data remain intact. Existing access JWTs remain valid
until expiry. Invalid/expired credentials return `401`, missing input returns `422`.

Import `Pivot-Engine.postman_collection.json` and one `Pivot-*.postman_environment.json` template. This is the canonical complete API inventory; legacy Instagram collections are retained for compatibility.

**Flutter developers:** every request’s keys, Dart types, and possible values — [FLUTTER-API-GUIDE.md](FLUTTER-API-GUIDE.md) (regenerate with `python scripts/gen_flutter_api_guide.py`).

Requests are ordered in 14 workflow folders. Branches are alternatives, not a script for sending every request. Replace placeholders, select a local/staging base URL, and run requests manually. Provider analysis may consume configured credits. Publishing, deletion, admin, and commercial mutations require deliberate review. Collection scripts never send requests, publish, scrape, or call a provider themselves.

1. Register or log in; declared token responses populate environment access/refresh tokens.
2. Set creator profile/questionnaire and explicitly confirm persistent constraints. Temporary steering stays version-scoped.
3. Open the returned Instagram authorization URL in a browser and complete legitimate consent. Provider callbacks require real state/signatures. Claim the session where applicable; inspect the connected account.
4. Start acquisition/analysis only for the intended connected account. Declared initiation responses capture `job_id` or `audit_id`; poll the corresponding status request until terminal, then inspect results. No automatic polling or billable retries are installed.
5. Select returned idea/version/plan/publication IDs explicitly where response schemas do not declare a reliable capture field. Generate, edit, plan, and export through the relevant branch. Immutable versions and selected-source restrictions still apply.

`Idempotency-Key` is retained per saved request in environment `request_key_<request ID>`. Retry unchanged input with that key. For a genuinely new mutation, clear that stored key first; an explicitly set `idempotency_key` overrides the retained key. Different input with an old key correctly returns a conflict.

Admin requests inherit bearer authentication. To use a configured service key instead, enable the disabled `X-Admin-Key` header and supply the environment secret. No credentials are included in templates. Export a scrubbed environment before sharing; response scripts can store real session tokens during manual use.

Regenerate offline after API changes:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.export_openapi
.\.venv\Scripts\python.exe -B -m scripts.export_engine_postman
.\.venv\Scripts\python.exe -B -m scripts.export_feature_api_map
```

`FEATURE-API-MAP.json` lists supporting routes and outstanding requirements for every F001–F144. API inventory coverage does not imply feature completion or live validation. Undeclared response schemas and missing contract mappings remain explicit gaps.
