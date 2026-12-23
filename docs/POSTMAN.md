> Current engine expansion (2026-11-03): see [ENGINE-API.md](ENGINE-API.md) and [FEATURE-TRACEABILITY.md](FEATURE-TRACEABILITY.md). Earlier notes below describe the original audit service and may be superseded: custom email/password auth, strict OAuth state, request idempotency, versioning, admin and commercial APIs are now present. Live readiness is tracked separately.

# Postman se API test kaise karein

Files:

- `postman/Instagram-Creator-Audit.postman_collection.json`
- `postman/Instagram-Creator-Audit.postman_environment.json`

## 0. Backend chalao

1. **Docker Desktop** open karo, engine green hone tak wait.
2. Project folder mein PowerShell:

```powershell
.\scripts\start-local.ps1
```

3. Check: browser mein [http://127.0.0.1:8000/ready](http://127.0.0.1:8000/ready) → `{"status":"ready"}`
4. Agar script naya `*.lhr.life` callback print kare, Meta → Business login settings → **OAuth redirect URIs** mein wahi URL Save karo (webhooks Step 3 nahi).

## 1. Postman import

1. Postman → **Import** → dono JSON files select karo.
2. Top-right environment: **Instagram Creator Audit — Local**
3. Environment edit: `instagram_username` = apna IG handle (e.g. `earnovalab`). Tester + Business/Creator account hona chahiye.

Collection pehle se `Authorization: Bearer {{access_token}}` use karti hai. Token claim ke baad auto-save hota hai.

## 2. Test order (important)

| Step | Request | Notes |
| --- | --- | --- |
| 1 | **0. Ops → Ready** | 200 + `ready` |
| 2 | **1. Auth → Connect** | Body mein username. Response: `authorization_url` + `session_id` (auto-save) |
| 3 | Browser | Console / response se `authorization_url` Chrome mein kholo → Instagram login/consent |
| 4 | Success page | `session_id` dikhega (already env mein hona chahiye) |
| 5 | **Claim session** | One-time JWT. `access_token` env mein save |
| 6 | **Me** + **Instagram → Account** | `instagram_connected: true` |
| 7 | **Add influencer** | Public handle. Phir **Poll job** completed tak |
| 8 | **List influencers** | `influencer_id` env mein manually paste (agar chahiye) |
| 9 | **Save questionnaire** | Sample body pehle se lagi hai |
| 10 | **Start audit** | Phir **Get audit progress** poll → **Get audit result** |

Jobs minutes le sakte hain (Apify + LLM). `job_id` / `audit_id` tests scripts se auto-save hote hain.

## 3. Common errors

| Error | Matlab |
| --- | --- |
| Ready fail / connection refused | Docker / `start-local.ps1` dubara |
| OAuth fail / tunnel 502 | Tunnel expire — `start-local.ps1` + Meta redirect update |
| `USERNAME_MISMATCH` | Connect wala username ≠ jo IG account login hua |
| `SESSION_NOT_READY` | OAuth pehle complete karo, ya session expire / already claimed |
| Audit `422` + `missing` | Influencers / questionnaire incomplete |
| `401` | Claim session dubara, ya Refresh token |

## 4. Password?

Nahi. Login sirf Instagram OAuth se hai: **Connect → browser → Claim session**.
