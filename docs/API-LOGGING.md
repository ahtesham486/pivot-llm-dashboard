# API logging

The API emits one metadata-only `api_access_completed` JSON event for every
`/api/v1/*` request. It includes `request_id`, method, redacted path, status,
duration in milliseconds, and response bytes. Exceptions emit
`api_access_exception` with the exception type and the same correlation fields.

Request bodies, response payloads, authorization headers, cookies, OAuth codes,
JWTs, and API keys are not included in access events. Detailed payload capture
remains separately opt-in through `API_DEBUG_LOGGING=true` and uses the existing
redaction and chunking safeguards.

## Production settings

```dotenv
API_ACCESS_LOGGING=true
API_DEBUG_LOGGING=false
```

## Docker log commands

```bash
docker compose logs --since=10m api worker
docker compose logs --since=10m api | grep -E 'api_access_(completed|exception)|request_failed|step_failed'
docker compose logs -f --tail=200 api worker
```

Use the `request_id` from the API response's `X-Request-ID` header to correlate
the client request with its access event and any downstream job logs.
