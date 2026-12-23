# Pivot Engine — Flutter API Guide

Source: `postman/Pivot-Engine.postman_collection.json` + `openapi.json`.

Yeh guide Flutter / Dart frontend ke liye hai: har API ke **request keys**, **possible values**, aur **response keys**.

## Flutter setup (short)

| Item | Value |
| --- | --- |
| Base URL | `http://127.0.0.1:8000` (local) ya `--dart-define=API_BASE_URL=...` |
| Auth header | `Authorization: Bearer <access_token>` |
| Content-Type | `application/json` (JSON bodies) |
| Idempotency | Mutations pe `Idempotency-Key: <unique>` (recommended) |
| Token storage | Web: `sessionStorage` keys `pivot.access` / `pivot.refresh` (see `EngineApi`) |

### Path rule (`frontend/lib/engine/api.dart`)

`EngineApi.request` automatically prefixes `/api/v1` unless the path already starts with `/api/` (or is `/ready`).

| Full HTTP path (Postman) | Flutter `request(...)` path |
| --- | --- |
| `/api/v1/auth/login` | `/auth/login` |
| `/api/v1/users/me` | `/me` or `/users/me` (jo aap call karte ho) |
| `/api/v1/jobs/{job_id}` | `/jobs/$jobId` |

Neeche har endpoint pe **Flutter path** short form di hai — wahi `api.request` mein use karo.

### Dart call pattern

```dart
// GET — EngineApi adds /api/v1
final json = await api.request('GET', '/me');

// POST with body
final json = await api.request('POST', '/auth/login', body: {
  'email': email,
  'password': password,
});

// Read fields safely
final token = json['access_token'] as String?;
final roles = (json['roles'] as List?)?.cast<String>() ?? [];
```

### Common error shape

| Key | Type | Notes |
| --- | --- | --- |
| `error` / `code` | `String` | machine code e.g. `RESOURCE_BUSY`, `UNAUTHORIZED` |
| `message` | `String` | human-readable |
| `details` | `dynamic` | optional extra |

---

## Table of contents

1. [01 — Authentication and User Management](#01-authentication-and-user-management) (11)
2. [02 — Creator Onboarding](#02-creator-onboarding) (10)
3. [03 — Social Account Integration](#03-social-account-integration) (15)
4. [04 — Content Acquisition](#04-content-acquisition) (2)
5. [05 — Content Analysis](#05-content-analysis) (26)
6. [06 — Creator Intelligence](#06-creator-intelligence) (32)
7. [07 — Influencer and Trend Intelligence](#07-influencer-and-trend-intelligence) (12)
8. [08 — Recommendation Engine](#08-recommendation-engine) (20)
9. [09 — Idea Development and Iteration](#09-idea-development-and-iteration) (16)
10. [10 — Content Planning](#10-content-planning) (22)
11. [11 — Publishing and Performance](#11-publishing-and-performance) (16)
12. [12 — Learning and Reporting](#12-learning-and-reporting) (8)
13. [13 — Brand and Commercial Workflows](#13-brand-and-commercial-workflows) (14)
14. [14 — Administration](#14-administration) (38)

## 01 — Authentication and User Management

### `POST` `/api/v1/auth/register` — Register

- **Flutter path:** `/auth/register`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `first_name` | yes | `String` | user ka first name, e.g. `Ali` |
| `last_name` | no | `String` | optional last name; default `` |
| `email` | yes | `String` | valid email string; Postman: `{{email}}` |
| `password` | yes | `String` | account password (min length server policy); Postman: `{{password}}` |
| `timezone` | no | `String` | IANA timezone e.g. `Europe/London`, `Asia/Karachi`; default `Europe/London` |
| `consent_version` | yes | `String` | current consent policy id from `/consent` / onboarding (string, 1–100 chars) |

<details><summary>Example request body</summary>

```json
{
  "first_name": "REPLACE_WITH_VALID_VALUE",
  "email": "{{email}}",
  "password": "{{password}}",
  "consent_version": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `access_token` | yes | `String` | login/register response ka `access_token` |
| `refresh_token` | yes | `String` | login/register response ka `refresh_token` |
| `token_type` | no | `String` | default `bearer` |
| `username` | no | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('POST', '/auth/register', body: {
  'first_name': /* str */,
  'email': /* str */,
  'password': /* str */,
  'consent_version': /* str */
});
```

---

### `POST` `/api/v1/auth/login` — Login

- **Flutter path:** `/auth/login`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `email` | yes | `String` | valid email string; Postman: `{{email}}` |
| `password` | yes | `String` | account password (min length server policy); Postman: `{{password}}` |

<details><summary>Example request body</summary>

```json
{
  "email": "{{email}}",
  "password": "{{password}}"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `access_token` | yes | `String` | login/register response ka `access_token` |
| `refresh_token` | yes | `String` | login/register response ka `refresh_token` |
| `token_type` | no | `String` | default `bearer` |
| `username` | no | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('POST', '/auth/login', body: {
  'email': /* str */,
  'password': /* str */
});
```

---

### `POST` `/api/v1/auth/refresh` — Refresh

- **Flutter path:** `/auth/refresh`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `refresh_token` | yes | `String` | login/register response ka `refresh_token`; Postman: `{{refresh_token}}` |

<details><summary>Example request body</summary>

```json
{
  "refresh_token": "{{refresh_token}}"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `access_token` | yes | `String` | login/register response ka `access_token` |
| `refresh_token` | yes | `String` | login/register response ka `refresh_token` |
| `token_type` | no | `String` | default `bearer` |
| `username` | no | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('POST', '/auth/refresh', body: {
  'refresh_token': /* str */
});
```

---

### `POST` `/api/v1/privacy/consent` — Privacy Decision

- **Flutter path:** `/privacy/consent`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Read the current consent policy before granting or withdrawing a purpose. Collective learning is separate and optional.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `purpose` | yes | `String` | enum: `processing`, `collective_learning`; example `processing` |
| `policy_version` | yes | `int` | range 1.0…None; example `1.0` |
| `granted` | yes | `bool` | example `false` |

<details><summary>Example request body</summary>

```json
{
  "purpose": "processing",
  "policy_version": 1.0,
  "granted": false
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `created_at` | yes | `String` | format `date-time` |
| `subject_id` | no | `dynamic` | see OpenAPI / live response |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('POST', '/privacy/consent', body: {
  'purpose': /* str */,
  'policy_version': /* float */,
  'granted': /* bool */
});
```

---

### `GET` `/api/v1/privacy/consent` — Privacy

- **Flutter path:** `/privacy/consent`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Read the current consent policy before granting or withdrawing a purpose. Collective learning is separate and optional.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `purposes` | yes | `Map<String, dynamic>` | nested JSON object |
| `policy` | yes | `Map<String, dynamic>` | nested JSON object |
| ↳ `policy.*` | — | nested | fields: `key`, `version`, `value` |
| `issued_report_policy` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('GET', '/privacy/consent');
```

---

### `GET` `/api/v1/privacy/consent/history` — Consent History

- **Flutter path:** `/privacy/consent/history`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Read the current consent policy before granting or withdrawing a purpose. Collective learning is separate and optional.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `cursor` | no | `String` | text / UUID / free-form string |
| `limit` | no | `int` | default `50` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `kind`, `created_at`, `subject_id`, `data` |
| `next_cursor` | no | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('GET', '/privacy/consent/history');
```

---

### `POST` `/api/v1/auth/connect` — Connect With Username

- **Flutter path:** `/auth/connect`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders. Start Instagram OAuth login/signup. No password — Meta is the identity provider.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `username` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "username": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `session_id` | yes | `String` | text / UUID / free-form string |
| `authorization_url` | yes | `String` | text / UUID / free-form string |
| `username` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/auth/connect', body: {
  'username': /* str */
});
```

---

### `GET` `/api/v1/auth/session/{session_id}` — Claim Session

- **Flutter path:** `/auth/session/{session_id}`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders. One-time exchange after Instagram OAuth callback. Returns API JWTs.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `session_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `access_token` | yes | `String` | login/register response ka `access_token` |
| `refresh_token` | yes | `String` | login/register response ka `refresh_token` |
| `token_type` | no | `String` | default `bearer` |
| `username` | no | `dynamic` | see OpenAPI / live response |

---

### `GET` `/api/v1/me` — Me

- **Flutter path:** `/me`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/me');
```

---

### `DELETE` `/api/v1/me` — Remove Me

- **Flutter path:** `/me`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/privacy/cleanup-expired` — Privacy Cleanup

- **Flutter path:** `/privacy/cleanup-expired`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Read the current consent policy before granting or withdrawing a purpose. Collective learning is separate and optional.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `uploads` | yes | `int` | whole number |
| `derived_rows` | yes | `int` | whole number |
| `source_evidence_disabled` | yes | `int` | whole number |

---

## 02 — Creator Onboarding

### `PUT` `/api/v1/creator/profile` — Put Profile

- **Flutter path:** `/creator/profile`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `creator_name` | yes | `String` | example _required — real value bhejo_ |
| `username` | yes | `String` | example _required — real value bhejo_ |
| `country` | yes | `String` | example _required — real value bhejo_ |
| `content_areas` | yes | `List<String>` | JSON array |
| `primary_platforms` | no | `List<String>` | JSON array |
| `goals` | yes | `List<String>` | enum: `followers`, `engagement`, `personal_brand`, `monetize`, `product`, `brand_deals` |
| `timezone` | no | `String` | IANA timezone e.g. `Europe/London`, `Asia/Karachi`; default `Europe/London` |
| `language` | no | `String` | default `auto` |
| `strategy` | no | `String` | enum: `balanced`, `grow`, `engage`, `both`; default `balanced` |
| `ambition` | no | `String` | enum: `consistent`, `grow_fast`, `viral`; default `consistent` |
| `time_available_minutes` | no | `int` | default `30`; range 5.0…480.0 |
| `constraints` | no | `List<String>` | JSON array |
| `leader_tier` | no | `dynamic` | see OpenAPI / live response |
| `tone` | no | `String` | default `` |
| `paused` | no | `bool` | default `False` |
| `daily_auto_generate` | no | `bool` | default `False` |
| `daily_story_auto_generate` | no | `bool` | default `False` |
| `daily_story_count` | no | `int` | enum: `2`, `3`; default `3` |
| `daily_delivery_time` | no | `String` | default `09:00` |
| `holiday_until` | no | `dynamic` | see OpenAPI / live response |
| `photo_upload_id` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "creator_name": "REPLACE_WITH_VALID_VALUE",
  "username": "REPLACE_WITH_VALID_VALUE",
  "country": "REPLACE_WITH_VALID_VALUE",
  "content_areas": [
    "REPLACE_WITH_VALID_VALUE"
  ],
  "goals": [
    "followers"
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |
| `timezone` | yes | `String` | IANA timezone e.g. `Europe/London`, `Asia/Karachi` |
| `consent_version` | no | `dynamic` | current consent policy id from `/consent` / onboarding (string, 1–100 chars) |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/creator/profile', body: {
  'creator_name': /* str */,
  'username': /* str */,
  'country': /* str */,
  'content_areas': /* list */,
  'goals': /* list */
});
```

---

### `GET` `/api/v1/creator/profile` — Profile

- **Flutter path:** `/creator/profile`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |
| `timezone` | yes | `String` | IANA timezone e.g. `Europe/London`, `Asia/Karachi` |
| `consent_version` | no | `dynamic` | current consent policy id from `/consent` / onboarding (string, 1–100 chars) |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/profile');
```

---

### `GET` `/api/v1/questionnaire/schema` — Questionnaire Schema

- **Flutter path:** `/questionnaire/schema`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders. Complete authentication first.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/questionnaire/schema');
```

---

### `PUT` `/api/v1/questionnaire` — Put Questionnaire

- **Flutter path:** `/questionnaire`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `niche` | yes | `String` | example _required — real value bhejo_ |
| `sub_niche` | no | `String` | default `` |
| `category` | yes | `String` | example _required — real value bhejo_ |
| `target_audience` | yes | `Map<String, dynamic>` | nested JSON object |
| ↳ `target_audience.*` | — | nested | fields: `age`, `gender`, `location`, `language` |
| `goals` | yes | `List<String>` | enum: `followers`, `leads`, `sales`, `brand_deals` |
| `monetization_status` | yes | `String` | example _required — real value bhejo_ |
| `posts_per_week` | yes | `int` | range 1.0…50.0; example `1.0` |
| `tone` | yes | `String` | example _required — real value bhejo_ |
| `camera_boundaries` | yes | `String` | example _required — real value bhejo_ |
| `disliked_content` | no | `String` | default `` |
| `competitors` | no | `List<String>` | JSON array |
| `products_services` | no | `String` | default `` |
| `cta_preference` | yes | `String` | enum: `follow`, `DM`, `link`, `WhatsApp`, `other`; example `follow` |
| `output_language` | no | `String` | enum: `auto`, `Urdu`, `Roman Urdu`, `Arabic`, `English`, `mixed`; default `auto` |

<details><summary>Example request body</summary>

```json
{
  "niche": "REPLACE_WITH_VALID_VALUE",
  "category": "REPLACE_WITH_VALID_VALUE",
  "target_audience": {
    "age": "REPLACE_WITH_VALID_VALUE",
    "gender": "REPLACE_WITH_VALID_VALUE",
    "location": "REPLACE_WITH_VALID_VALUE",
    "language": "REPLACE_WITH_VALID_VALUE"
  },
  "goals": [
    "followers"
  ],
  "monetization_status": "REPLACE_WITH_VALID_VALUE",
  "posts_per_week": 1.0,
  "tone": "REPLACE_WITH_VALID_VALUE",
  "camera_boundaries": "REPLACE_WITH_VALID_VALUE",
  "cta_preference": "follow"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('PUT', '/questionnaire', body: {
  'niche': /* str */,
  'category': /* str */,
  'target_audience': /* dict */,
  'goals': /* list */,
  'monetization_status': /* str */,
  'posts_per_week': /* float */,
  'tone': /* str */,
  'camera_boundaries': /* str */,
  'cta_preference': /* str */
});
```

---

### `GET` `/api/v1/questionnaire` — Get Questionnaire

- **Flutter path:** `/questionnaire`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/questionnaire');
```

---

### `GET` `/api/v1/creator/constraints` — Get Constraints

- **Flutter path:** `/creator/constraints`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `constraints` | yes | `List<String>` | JSON array |
| `temporary_steering_is_persistent` | no | `bool` | default `False` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/constraints');
```

---

### `POST` `/api/v1/creator/constraints/confirm` — Confirm Constraint

- **Flutter path:** `/creator/constraints/confirm`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `action` | yes | `String` | enum: `add`, `remove`; example `add` |
| `constraint` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true,
  "action": "add",
  "constraint": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `decision_id` | yes | `String` | text / UUID / free-form string |
| `constraints` | yes | `List<String>` | JSON array |
| `changed` | yes | `bool` | `true` | `false` |
| `scope` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/creator/constraints/confirm', body: {
  'confirmed': /* bool */,
  'action': /* str */,
  'constraint': /* str */
});
```

---

### `GET` `/api/v1/onboarding` — Onboarding

- **Flutter path:** `/onboarding`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `progress` | no | `Map<String, dynamic>` | nested JSON object |
| `ingestion` | yes | `Map<String, dynamic>` | nested JSON object |
| `steps` | yes | `List<Map<String, dynamic>>` | JSON array |
| `platforms` | yes | `List<Map<String, dynamic>>` | JSON array |
| `leading_creators` | yes | `Map<String, dynamic>` | nested JSON object |
| `analysis` | yes | `dynamic` | see OpenAPI / live response |
| `unsupported_platforms` | yes | `List<String>` | JSON array |
| `policy_version` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('GET', '/onboarding');
```

---

### `PUT` `/api/v1/onboarding/progress` — Put Onboarding Progress

- **Flutter path:** `/onboarding/progress`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `current_step` | yes | `int` | range 1.0…4.0; example `1.0` |
| `dashboard_ready` | no | `bool` | default `False` |
| `follower_ranges` | no | `Map<String, dynamic>` | nested JSON object |
| `posting_frequencies` | no | `Map<String, dynamic>` | nested JSON object |

<details><summary>Example request body</summary>

```json
{
  "current_step": 1.0
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `progress` | no | `Map<String, dynamic>` | nested JSON object |
| `ingestion` | yes | `Map<String, dynamic>` | nested JSON object |
| `steps` | yes | `List<Map<String, dynamic>>` | JSON array |
| `platforms` | yes | `List<Map<String, dynamic>>` | JSON array |
| `leading_creators` | yes | `Map<String, dynamic>` | nested JSON object |
| `analysis` | yes | `dynamic` | see OpenAPI / live response |
| `unsupported_platforms` | yes | `List<String>` | JSON array |
| `policy_version` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/onboarding/progress', body: {
  'current_step': /* float */
});
```

---

### `POST` `/api/v1/onboarding/start-analysis` — Start Onboarding Analysis

- **Flutter path:** `/onboarding/start-analysis`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

## 03 — Social Account Integration

### `GET` `/api/v1/instagram/connect` — Connect

- **Flutter path:** `/instagram/connect`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Reconnect Instagram while already logged in.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `authorization_url` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('GET', '/instagram/connect');
```

---

### `GET` `/api/v1/instagram/callback` — Callback

- **Flutter path:** `/instagram/callback`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders. Complete authentication first. Provider callback branch: use legitimate OAuth state or signed provider payload, never a fabricated signature. Instagram OAuth redirect.  Supports: - Postman `/auth/connect` URLs (signed `state` + claimed usern...

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `state` | no | `String` | default `` |
| `code` | no | `String` | default `` |
| `error` | no | `String` | default `` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/instagram/callback');
```

---

### `GET` `/api/v1/instagram/account` — Account

- **Flutter path:** `/instagram/account`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `connected` | yes | `bool` | `true` | `false` |
| `profile` | yes | `dynamic` | see OpenAPI / live response |
| `expires_at` | yes | `dynamic` | see OpenAPI / live response |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('GET', '/instagram/account');
```

---

### `GET` `/api/v1/platforms` — Platforms

- **Flutter path:** `/platforms`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `supported`, `connected`, `status`, `capabilities`, `account_id` |
| `launch_scope` | no | `String` | default `instagram_first` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/platforms');
```

---

### `PUT` `/api/v1/instagram/sync-preferences` — Sync Preferences

- **Flutter path:** `/instagram/sync-preferences`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. OAuth queues initial acquisition automatically. Manual sync returns a durable job; inspect sync state and posts after completion. Automatic discovery can be paused independently.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `automatic_discovery` | yes | `bool` | example `false` |

<details><summary>Example request body</summary>

```json
{
  "automatic_discovery": false
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `automatic_discovery` | yes | `bool` | `true` | `false` |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/instagram/sync-preferences', body: {
  'automatic_discovery': /* bool */
});
```

---

### `POST` `/api/v1/instagram/sync` — Synchronize

- **Flutter path:** `/instagram/sync`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. OAuth queues initial acquisition automatically. Manual sync returns a durable job; inspect sync state and posts after completion. Automatic discovery can be paused independently.  Idempotency key is retained pe...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `mode` | no | `String` | enum: `bootstrap`, `discover`, `reconnect`; default `discover` |
| `force` | no | `bool` | default `False` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/instagram/sync` — Sync State

- **Flutter path:** `/instagram/sync`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. OAuth queues initial acquisition automatically. Manual sync returns a durable job; inspect sync state and posts after completion. Automatic discovery can be paused independently.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `account_id` | yes | `String` | text / UUID / free-form string |
| `provider_user_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('GET', '/instagram/sync');
```

---

### `GET` `/api/v1/instagram/posts` — Posts

- **Flutter path:** `/instagram/posts`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `cursor` | no | `String` | text / UUID / free-form string |
| `limit` | no | `int` | default `50` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `media_id`, `format`, `published_at`, `data` |
| `next_cursor` | no | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('GET', '/instagram/posts');
```

---

### `POST` `/api/v1/instagram/posts/{post_id}/analyze` — Analyze

- **Flutter path:** `/instagram/posts/{post_id}/analyze`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Use an ingested post ID from GET instagram/posts for the current provider identity.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a ge...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `post_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/instagram/posts/{post_id}/extract-caption` — Extract Caption

- **Flutter path:** `/instagram/posts/{post_id}/extract-caption`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Use an ingested post ID from GET instagram/posts for the current provider identity.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a ge...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `post_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/instagram/baselines` — Baselines

- **Flutter path:** `/instagram/baselines`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `account_id` | yes | `String` | text / UUID / free-form string |
| `provider_user_id` | yes | `String` | text / UUID / free-form string |
| `pre_connection` | no | `dynamic` | see OpenAPI / live response |
| `rolling` | no | `dynamic` | see OpenAPI / live response |
| `growth_rate` | no | `dynamic` | see OpenAPI / live response |
| `first_8_weeks` | no | `dynamic` | see OpenAPI / live response |
| `historical_d7_reconstructed` | no | `bool` | default `False` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/instagram/baselines');
```

---

### `POST` `/api/v1/instagram/data-deletion` — Deletion

- **Flutter path:** `/instagram/data-deletion`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders. Complete authentication first. Provider callback branch: use legitimate OAuth state or signed provider payload, never a fabricated signature.

_Request body: empty or server-defined._

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmation_code` | yes | `String` | text / UUID / free-form string |
| `url` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/instagram/deauthorize` — Deauthorize

- **Flutter path:** `/instagram/deauthorize`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders. Complete authentication first. Provider callback branch: use legitimate OAuth state or signed provider payload, never a fabricated signature.

_Request body: empty or server-defined._

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `success` | yes | `bool` | `true` | `false` |

---

### `DELETE` `/api/v1/instagram/disconnect` — Disconnect

- **Flutter path:** `/instagram/disconnect`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `GET` `/api/v1/instagram/data-deletion/status/{code}` — Deletion Status

- **Flutter path:** `/instagram/data-deletion/status/{code}`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders. Complete authentication first. Provider callback branch: use legitimate OAuth state or signed provider payload, never a fabricated signature.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `code` | `String` | UUID string from previous API |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmation_code` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

## 04 — Content Acquisition

### `POST` `/api/v1/sources/discover` — Discover Sources

- **Flutter path:** `/sources/discover`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `force` | no | `bool` | default `False` |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/metrics/sync` — Sync Metrics

- **Flutter path:** `/metrics/sync`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

## 05 — Content Analysis

### `POST` `/api/v1/analysis/profile` — Profile

- **Flutter path:** `/analysis/profile`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `force_refresh` | no | `bool` | default `False` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/analysis/reels` — Reels

- **Flutter path:** `/analysis/reels`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `limit` | no | `int` | default `50`; range 1.0…50.0 |
| `force_refresh` | no | `bool` | default `False` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/analysis/speech-capability` — Speech Capability

- **Flutter path:** `/analysis/speech-capability`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `provider` | yes | `String` | text / UUID / free-form string |
| `model` | yes | `String` | text / UUID / free-form string |
| `runtime_installed` | yes | `bool` | `true` | `false` |
| `video_visual_understanding` | no | `bool` | default `False` |
| `paid_speech_enabled` | no | `bool` | default `False` |
| `policy_version` | no | `int` | default `0` |
| `model_cached` | no | `bool` | default `False` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/analysis/speech-capability');
```

---

### `GET` `/api/v1/analysis/admission/{post_id}` — Inspect Admission

- **Flutter path:** `/analysis/admission/{post_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use an ingested post ID from GET instagram/posts for the current provider identity.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `post_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `post_id` | yes | `String` | text / UUID / free-form string |
| `tier` | yes | `String` | enum: `metadata`, `mid`, `deep` |
| `reason` | yes | `String` | text / UUID / free-form string |
| `expensive_video_visual_analysis` | no | `bool` | default `False` |

---

### `POST` `/api/v1/analysis/content` — Analyze

- **Flutter path:** `/analysis/content`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `post_id` | no | `dynamic` | see OpenAPI / live response |
| `upload_id` | no | `dynamic` | see OpenAPI / live response |
| `allow_external_analysis` | yes | `bool` | example `true` |

<details><summary>Example request body</summary>

```json
{
  "allow_external_analysis": true
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/analysis/content', body: {
  'allow_external_analysis': /* bool */
});
```

---

### `GET` `/api/v1/analysis/content/{review_id}` — Review

- **Flutter path:** `/analysis/content/{review_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `review_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

---

### `POST` `/api/v1/analysis/contrasting` — Deep

- **Flutter path:** `/analysis/contrasting`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `count` | no | `int` | default `8`; range 5.0…10.0 |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/uploads` — Upload

- **Flutter path:** `/uploads`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Multipart form fields**

| Key | Type | Notes |
| --- | --- | --- |
| `file` | `http.MultipartFile` | form field; type=`file`; example `null` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `GET` `/api/v1/uploads/{upload_id}` — Uploaded File

- **Flutter path:** `/uploads/{upload_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `upload_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `DELETE` `/api/v1/uploads/{upload_id}` — Remove Upload

- **Flutter path:** `/uploads/{upload_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `upload_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `upload_id` | yes | `String` | text / UUID / free-form string |
| `status` | no | `String` | default `deleted` |
| `derived_rows` | yes | `int` | whole number |
| `disk_cleanup_pending` | yes | `bool` | `true` | `false` |

---

### `POST` `/api/v1/uploads/{upload_id}/transcription` — Transcribe Upload

- **Flutter path:** `/uploads/{upload_id}/transcription`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `upload_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/visual-reviews` — Visual Review

- **Flutter path:** `/visual-reviews`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `format` | yes | `String` | enum: `static`, `carousel`; example `static` |
| `upload_ids` | yes | `List<String>` | JSON array |
| `expected_count` | yes | `int` | range 1.0…20.0; example `1.0` |
| `source_positions` | no | `dynamic` | see OpenAPI / live response |
| `allow_external_analysis` | yes | `bool` | example `true` |

<details><summary>Example request body</summary>

```json
{
  "format": "static",
  "upload_ids": [
    "REPLACE_WITH_VALID_VALUE"
  ],
  "expected_count": 1.0,
  "allow_external_analysis": true
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/visual-reviews', body: {
  'format': /* str */,
  'upload_ids': /* list */,
  'expected_count': /* float */,
  'allow_external_analysis': /* bool */
});
```

---

### `GET` `/api/v1/visual-reviews/{review_id}` — Visual Review Result

- **Flutter path:** `/visual-reviews/{review_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `review_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `review_id` | yes | `String` | text / UUID / free-form string |
| `format` | yes | `String` | enum: `static`, `carousel` |
| `status` | yes | `String` | text / UUID / free-form string |
| `assets` | yes | `List<Map<String, dynamic>>` | JSON array |
| `sequence` | yes | `dynamic` | see OpenAPI / live response |
| `provided_count` | yes | `int` | whole number |
| `expected_count` | yes | `int` | whole number |
| `confidence_calibrated` | yes | `bool` | `true` | `false` |
| `learning_eligible` | yes | `bool` | `true` | `false` |
| `expires_at` | yes | `String` | format `date-time` |

---

### `GET` `/api/v1/visual-reviews/{review_id}/integrity` — Visual Integrity

- **Flutter path:** `/visual-reviews/{review_id}/integrity`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `review_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `review_id` | yes | `String` | text / UUID / free-form string |
| `watermark_status` | yes | `String` | enum: `not_checkable`, `potential_platform_watermark`, `no_platform_watermark_observed`, `review_needed` |
| `marks` | yes | `List<dynamic>` | JSON array |
| ↳ `marks.*` | — | nested | fields: `asset_key`, `kind`, `name`, `region`, `evidence`, `confidence`, `disposition` |
| `repeated_asset_keys` | yes | `List<String>` | JSON array |
| `originality_status` | yes | `String` | text / UUID / free-form string |
| `automatic_penalty` | yes | `bool` | `true` | `false` |
| `limitations` | yes | `List<String>` | JSON array |

---

### `GET` `/api/v1/publications/{publication_id}/media-assets` — Native Media Assets

- **Flutter path:** `/publications/{publication_id}/media-assets`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `assets` | yes | `List<Map<String, dynamic>>` | JSON array |
| `complete` | yes | `bool` | `true` | `false` |

---

### `POST` `/api/v1/publications/{publication_id}/visual-review` — Native Media Review

- **Flutter path:** `/publications/{publication_id}/visual-review`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `allow_external_analysis` | yes | `bool` | example `true` |

<details><summary>Example request body</summary>

```json
{
  "allow_external_analysis": true
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/publications/{publication_id}/visual-review', body: {
  'allow_external_analysis': /* bool */
});
```

---

### `GET` `/api/v1/jobs` — Jobs

- **Flutter path:** `/jobs`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `cursor` | no | `String` | text / UUID / free-form string |
| `limit` | no | `int` | default `20` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `status`, `kind`, `steps`, `warnings`, `cost_totals`, `result`, `retry_budget` |
| `next_cursor` | no | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('GET', '/jobs');
```

---

### `GET` `/api/v1/jobs/{job_id}` — Job

- **Flutter path:** `/jobs/{job_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `job_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `steps` | yes | `Map<String, dynamic>` | nested JSON object |
| `warnings` | yes | `List<String>` | JSON array |
| `cost_totals` | yes | `Map<String, dynamic>` | nested JSON object |
| `result` | no | `dynamic` | see OpenAPI / live response |
| `retry_budget` | no | `Map<String, dynamic>` | nested JSON object |

---

### `POST` `/api/v1/jobs/{job_id}/cancel` — Cancel Job

- **Flutter path:** `/jobs/{job_id}/cancel`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `job_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `steps` | yes | `Map<String, dynamic>` | nested JSON object |
| `warnings` | yes | `List<String>` | JSON array |
| `cost_totals` | yes | `Map<String, dynamic>` | nested JSON object |
| `result` | no | `dynamic` | see OpenAPI / live response |
| `retry_budget` | no | `Map<String, dynamic>` | nested JSON object |

---

### `POST` `/api/v1/jobs/{job_id}/retry` — Retry Job

- **Flutter path:** `/jobs/{job_id}/retry`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.  Idempotency key is retained per saved request for safe ret...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `job_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `steps` | yes | `Map<String, dynamic>` | nested JSON object |
| `warnings` | yes | `List<String>` | JSON array |
| `cost_totals` | yes | `Map<String, dynamic>` | nested JSON object |
| `result` | no | `dynamic` | see OpenAPI / live response |
| `retry_budget` | no | `Map<String, dynamic>` | nested JSON object |

---

### `POST` `/api/v1/deep-dive` — Deep Dive

- **Flutter path:** `/deep-dive`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `reel_shortcodes` | no | `List<String>` | JSON array |
| `count` | no | `int` | default `3`; range 1.0…3.0 |
| `force_refresh` | no | `bool` | default `False` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/analysis/{job_id}` — Job Status

- **Flutter path:** `/analysis/{job_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `job_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `steps` | yes | `Map<String, dynamic>` | nested JSON object |
| `warnings` | yes | `List<String>` | JSON array |
| `cost_totals` | yes | `Map<String, dynamic>` | nested JSON object |
| `result` | yes | `dynamic` | see OpenAPI / live response |

---

### `POST` `/api/v1/content-ideas/{idea_id}/pre-post` — Draft

- **Flutter path:** `/content-ideas/{idea_id}/pre-post`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | range 1.0…None; example `1.0` |
| `transcript` | yes | `String` | example _required — real value bhejo_ |
| `transcript_source` | no | `String` | enum: `creator_supplied`, `provider`; default `creator_supplied` |
| `save` | no | `bool` | default `False` |

<details><summary>Example request body</summary>

```json
{
  "version": 1.0,
  "transcript": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/pre-post', body: {
  'version': /* float */,
  'transcript': /* str */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/pre-post/upload` — Draft Upload

- **Flutter path:** `/content-ideas/{idea_id}/pre-post/upload`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | range 1.0…None; example `1.0` |
| `upload_id` | yes | `String` | example _required — real value bhejo_ |
| `save` | no | `bool` | default `False` |

<details><summary>Example request body</summary>

```json
{
  "version": 1.0,
  "upload_id": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/pre-post/upload', body: {
  'version': /* float */,
  'upload_id': /* str */
});
```

---

### `GET` `/api/v1/deep-dive/{job_id}` — Get Deep Dive

- **Flutter path:** `/deep-dive/{job_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `job_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `steps` | yes | `Map<String, dynamic>` | nested JSON object |
| `warnings` | yes | `List<String>` | JSON array |
| `cost_totals` | yes | `Map<String, dynamic>` | nested JSON object |
| `result` | yes | `dynamic` | see OpenAPI / live response |

---

### `GET` `/api/v1/pre-post/{review_id}` — Draft Result

- **Flutter path:** `/pre-post/{review_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `review_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

## 06 — Creator Intelligence

### `PUT` `/api/v1/creator/day-preference` — Set Day

- **Flutter path:** `/creator/day-preference`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Preferences apply only to the creator-local day. Effort feedback is explicitly creator-reported and requires an owned idea.  Idempotency k...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `ambition` | yes | `String` | enum: `consistent`, `grow_fast`, `viral`; example `consistent` |
| `time_available_minutes` | yes | `int` | range 5.0…480.0; example `5.0` |

<details><summary>Example request body</summary>

```json
{
  "ambition": "consistent",
  "time_available_minutes": 5.0
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/creator/day-preference', body: {
  'ambition': /* str */,
  'time_available_minutes': /* float */
});
```

---

### `GET` `/api/v1/creator/day-preference` — Day

- **Flutter path:** `/creator/day-preference`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Preferences apply only to the creator-local day. Effort feedback is explicitly creator-reported and requires an owned idea.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/day-preference');
```

---

### `POST` `/api/v1/creator/day-preference/feedback` — Feedback

- **Flutter path:** `/creator/day-preference/feedback`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Preferences apply only to the creator-local day. Effort feedback is explicitly creator-reported and requires an owned idea.  Idempotency k...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `idea_id` | yes | `String` | example _required — real value bhejo_ |
| `tier` | yes | `String` | enum: `quick`, `standard`, `pro`; example `quick` |
| `actual_minutes` | yes | `int` | range 1.0…480.0; example `1.0` |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true,
  "idea_id": "REPLACE_WITH_VALID_VALUE",
  "tier": "quick",
  "actual_minutes": 1.0
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('POST', '/creator/day-preference/feedback', body: {
  'confirmed': /* bool */,
  'idea_id': /* str */,
  'tier': /* str */,
  'actual_minutes': /* float */
});
```

---

### `POST` `/api/v1/creator/niche-mix/refresh` — Refresh Niche Mix

- **Flutter path:** `/creator/niche-mix/refresh`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. After ingestion/analysis, queue identity refresh and inspect its completed job before reading DNA/fingerprint. Correct only observed sourc...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/creator/niche-mix` — Niche Mix

- **Flutter path:** `/creator/niche-mix`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. After ingestion/analysis, queue identity refresh and inspect its completed job before reading DNA/fingerprint. Correct only observed sourc...

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `status` | yes | `String` | enum: `available`, `not_inferred` |
| `data` | yes | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/niche-mix');
```

---

### `PATCH` `/api/v1/creator/niche-mix/corrections` — Correct Niches

- **Flutter path:** `/creator/niche-mix/corrections`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. After ingestion/analysis, queue identity refresh and inspect its completed job before reading DNA/fingerprint. Correct only observed sourc...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `expected_source_fingerprint` | yes | `String` | example _required — real value bhejo_ |
| `changes` | yes | `Map<String, dynamic>` | nested JSON object |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true,
  "expected_source_fingerprint": "REPLACE_WITH_VALID_VALUE",
  "changes": {}
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('PATCH', '/creator/niche-mix/corrections', body: {
  'confirmed': /* bool */,
  'expected_source_fingerprint': /* str */,
  'changes': /* dict */
});
```

---

### `POST` `/api/v1/creator/identity/refresh` — Refresh

- **Flutter path:** `/creator/identity/refresh`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. After ingestion/analysis, queue identity refresh and inspect its completed job before reading DNA/fingerprint. Correct only observed sourc...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/creator/identity` — View

- **Flutter path:** `/creator/identity`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. After ingestion/analysis, queue identity refresh and inspect its completed job before reading DNA/fingerprint. Correct only observed sourc...

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/identity');
```

---

### `PATCH` `/api/v1/creator/identity` — Correct

- **Flutter path:** `/creator/identity`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. After ingestion/analysis, queue identity refresh and inspect its completed job before reading DNA/fingerprint. Correct only observed sourc...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `expected_version` | yes | `int` | range 0.0…None; example `0.0` |
| `values` | yes | `Map<String, dynamic>` | nested JSON object |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true,
  "expected_version": 0.0,
  "values": {
    "voice": [
      "REPLACE_WITH_VALID_VALUE"
    ],
    "tone": [
      "REPLACE_WITH_VALID_VALUE"
    ],
    "subjects": [
      "REPLACE_WITH_VALID_VALUE"
    ],
    "formats": [
      "REPLACE_WITH_VALID_VALUE"
    ],
    "visual_identity": [
      "REPLACE_WITH_VALID_VALUE"
    ]
  }
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('PATCH', '/creator/identity', body: {
  'confirmed': /* bool */,
  'expected_version': /* float */,
  'values': /* dict */
});
```

---

### `PUT` `/api/v1/creator/protected-subjects` — Subjects

- **Flutter path:** `/creator/protected-subjects`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `expected_version` | yes | `int` | range 0.0…None; example `0.0` |
| `subjects` | yes | `List<dynamic>` | JSON array |
| ↳ `subjects.*` | — | nested | fields: `subject_id`, `kind`, `name` |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true,
  "expected_version": 0.0,
  "subjects": [
    {
      "subject_id": "REPLACE_WITH_VALID_VALUE",
      "kind": "dish",
      "name": "REPLACE_WITH_VALID_VALUE"
    }
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/creator/protected-subjects', body: {
  'confirmed': /* bool */,
  'expected_version': /* float */,
  'subjects': /* list */
});
```

---

### `GET` `/api/v1/creator/identity-policy` — Current Policy

- **Flutter path:** `/creator/identity-policy`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. After ingestion/analysis, queue identity refresh and inspect its completed job before reading DNA/fingerprint. Correct only observed sourc...

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/identity-policy');
```

---

### `GET` `/api/v1/creator/niche-fingerprint` — Fingerprint

- **Flutter path:** `/creator/niche-fingerprint`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. After ingestion/analysis, queue identity refresh and inspect its completed job before reading DNA/fingerprint. Correct only observed sourc...

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/niche-fingerprint');
```

---

### `GET` `/api/v1/creator/leader-relevance` — Relevance

- **Flutter path:** `/creator/leader-relevance`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/leader-relevance');
```

---

### `GET` `/api/v1/creator/dna` — Dna

- **Flutter path:** `/creator/dna`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `identity` | yes | `Map<String, dynamic>` | nested JSON object |
| `qualified_performance_patterns` | yes | `List<dynamic>` | JSON array |
| ↳ `qualified_performance_patterns.*` | — | nested | fields: `account_id`, `provider_user_id`, `pattern_id`, `label`, `feature`, `format`, `metric`, `denominator`, `evidence_class`, `qualification`, `confidence`, `source_ids`… |
| `multi_niche_profile` | yes | `dynamic` | see OpenAPI / live response |
| `mode` | yes | `String` | text / UUID / free-form string |
| `evidence_run_id` | yes | `dynamic` | see OpenAPI / live response |
| `limitations` | yes | `List<String>` | JSON array |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/dna');
```

---

### `GET` `/api/v1/audience/requests` — Requests

- **Flutter path:** `/audience/requests`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/audience/requests');
```

---

### `GET` `/api/v1/creator/discovery-audit` — Discovery Audit

- **Flutter path:** `/creator/discovery-audit`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `account_id` | yes | `dynamic` | see OpenAPI / live response |
| `fields` | yes | `List<Map<String, dynamic>>` | JSON array |
| `niches` | yes | `List<String>` | JSON array |
| `niche_provenance` | yes | `String` | text / UUID / free-form string |
| `creator_fields_updated_at` | yes | `dynamic` | see OpenAPI / live response |
| `platform_observed_at` | yes | `dynamic` | see OpenAPI / live response |
| `search_rank` | no | `dynamic` | see OpenAPI / live response |
| `discovery_gaps` | yes | `List<String>` | JSON array |
| `limitations` | yes | `List<String>` | JSON array |

**Flutter snippet**

```dart
final res = await api.request('GET', '/creator/discovery-audit');
```

---

### `PUT` `/api/v1/creator/discovery-fields` — Set Discovery Fields

- **Flutter path:** `/creator/discovery-fields`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `display_name` | no | `dynamic` | see OpenAPI / live response |
| `biography` | no | `dynamic` | see OpenAPI / live response |
| `website` | no | `dynamic` | see OpenAPI / live response |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `snapshot_id` | yes | `String` | text / UUID / free-form string |
| `fields` | yes | `Map<String, dynamic>` | nested JSON object |
| `provenance` | yes | `String` | text / UUID / free-form string |
| `instagram_profile_updated` | yes | `bool` | `true` | `false` |

---

### `GET` `/api/v1/dashboard` — Dashboard

- **Flutter path:** `/dashboard`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/dashboard');
```

---

### `GET` `/api/v1/metrics/definitions` — Metric Definitions

- **Flutter path:** `/metrics/definitions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `String` | text / UUID / free-form string |
| `platform` | yes | `String` | text / UUID / free-form string |
| `formats` | yes | `List<String>` | JSON array |
| `observation_basis` | yes | `String` | text / UUID / free-form string |
| `source_compatibility` | yes | `String` | text / UUID / free-form string |
| `counters` | yes | `Map<String, dynamic>` | nested JSON object |
| `rates` | yes | `Map<String, dynamic>` | nested JSON object |
| `missing_value` | no | `dynamic` | see OpenAPI / live response |
| `comparability` | yes | `List<String>` | JSON array |
| `confidence` | yes | `String` | text / UUID / free-form string |
| `inferred_metrics` | yes | `bool` | `true` | `false` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/metrics/definitions');
```

---

### `POST` `/api/v1/performance/patterns` — Create Pattern

- **Flutter path:** `/performance/patterns`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `label` | yes | `String` | example _required — real value bhejo_ |
| `description` | yes | `String` | example _required — real value bhejo_ |
| `feature` | yes | `String` | enum: `topic`, `hook`, `cta`, `structure`, `format`; example `topic` |
| `format` | yes | `String` | enum: `reel`, `carousel`, `static`, `story`; example `reel` |
| `metric` | yes | `String` | enum: `play_count`, `view_count`, `reach`, `likes_count`, `comments_count`, `saves_count`, `shares_count`, `attributed_follows`, `sales_count`, `subscription_conversions`; example `play_count` |
| `denominator` | yes | `String` | enum: `none`, `frozen_followers`, `reach`, `view_count`, `play_count`; example `none` |
| `members` | yes | `List<dynamic>` | JSON array |
| ↳ `members.*` | — | nested | fields: `publication_id`, `quote` |

<details><summary>Example request body</summary>

```json
{
  "label": "REPLACE_WITH_VALID_VALUE",
  "description": "REPLACE_WITH_VALID_VALUE",
  "feature": "topic",
  "format": "reel",
  "metric": "play_count",
  "denominator": "none",
  "members": [
    {
      "publication_id": "REPLACE_WITH_VALID_VALUE",
      "quote": "REPLACE_WITH_VALID_VALUE"
    }
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `pattern_id` | yes | `String` | text / UUID / free-form string |
| `status` | no | `String` | default `registered_unproven` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/performance/patterns', body: {
  'label': /* str */,
  'description': /* str */,
  'feature': /* str */,
  'format': /* str */,
  'metric': /* str */,
  'denominator': /* str */,
  'members': /* list */
});
```

---

### `GET` `/api/v1/performance/patterns` — Get Patterns

- **Flutter path:** `/performance/patterns`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `account_id` | yes | `dynamic` | see OpenAPI / live response |
| `provider_user_id` | no | `dynamic` | see OpenAPI / live response |
| `mode` | yes | `String` | enum: `peer_led`, `blended`, `own_led` |
| `proposed_mode` | yes | `String` | enum: `peer_led`, `blended`, `own_led` |
| `transition_confirmations` | yes | `int` | whole number |
| `positive_patterns` | yes | `int` | whole number |
| `prior_weight` | yes | `double` | number |
| `patterns` | yes | `List<dynamic>` | JSON array |
| ↳ `patterns.*` | — | nested | fields: `account_id`, `provider_user_id`, `pattern_id`, `label`, `feature`, `format`, `metric`, `denominator`, `evidence_class`, `qualification`, `confidence`, `source_ids`… |
| `exclusions` | yes | `List<String>` | JSON array |

**Flutter snippet**

```dart
final res = await api.request('GET', '/performance/patterns');
```

---

### `POST` `/api/v1/performance/patterns/discover` — Discover Pattern Jobs

- **Flutter path:** `/performance/patterns/discover`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `format` | no | `String` | enum: `reel`, `carousel`, `static`, `story`; default `reel` |
| `metric` | no | `String` | enum: `play_count`, `view_count`, `reach`, `likes_count`, `comments_count`, `saves_count`, `shares_count`, `attributed_follows`, `sales_count`, `subscription_conversions`; default `likes_count` |
| `denominator` | no | `String` | enum: `none`, `frozen_followers`, `reach`, `view_count`, `play_count`; default `frozen_followers` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/performance/patterns/refresh` — Refresh Patterns

- **Flutter path:** `/performance/patterns/refresh`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/performance/reliability` — Get Reliability

- **Flutter path:** `/performance/reliability`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `format` | no | `String` | enum: `reel`, `carousel`, `static`, `story`; default `reel` |
| `metric` | no | `String` | enum: `play_count`, `view_count`, `likes_count`, `comments_count`, `saves_count`, `shares_count`; default `likes_count` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `status` | yes | `String` | enum: `available`, `unavailable` |
| `percentile` | no | `dynamic` | see OpenAPI / live response |
| `own_post_count` | yes | `int` | whole number |
| `cohort_creators` | no | `int` | default `0` |
| `cohort_provenance` | no | `dynamic` | see OpenAPI / live response |
| `checkpoint` | no | `String` | default `d7` |
| `denominator` | no | `String` | default `frozen_followers` |
| `policy_version` | yes | `dynamic` | see OpenAPI / live response |
| `separate_from_personal_dna` | no | `bool` | default `True` |
| `estimate_scope` | no | `String` | default `permitted_cohort_descriptive_percentile` |
| `exclusions` | yes | `List<String>` | JSON array |

**Flutter snippet**

```dart
final res = await api.request('GET', '/performance/reliability');
```

---

### `DELETE` `/api/v1/audience/comments/{comment_id}` — Delete Comment

- **Flutter path:** `/audience/comments/{comment_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `comment_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/audience/posts/{post_id}/classify` — Classify Comments

- **Flutter path:** `/audience/posts/{post_id}/classify`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use an ingested post ID from GET instagram/posts for the current provider identity.  Idempotency key is retained per saved request for saf...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `post_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/audience/posts/{post_id}/collect` — Collect Comments

- **Flutter path:** `/audience/posts/{post_id}/collect`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use an ingested post ID from GET instagram/posts for the current provider identity.  Idempotency key is retained per saved request for saf...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `post_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/audience/posts/{post_id}/comments` — Import Comments

- **Flutter path:** `/audience/posts/{post_id}/comments`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use an ingested post ID from GET instagram/posts for the current provider identity.  Idempotency key is retained per saved request for saf...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `post_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `comments` | yes | `List<dynamic>` | JSON array |
| ↳ `comments.*` | — | nested | fields: `id`, `account_id`, `text`, `likes`, `created_at`, `creator`, `hidden`, `spam` |
| `post_caption` | no | `String` | default `` |
| `completeness` | no | `String` | enum: `partial`, `complete`; default `partial` |

<details><summary>Example request body</summary>

```json
{
  "comments": [
    {
      "id": "REPLACE_WITH_VALID_VALUE",
      "account_id": "REPLACE_WITH_VALID_VALUE",
      "text": "REPLACE_WITH_VALID_VALUE",
      "created_at": "2026-11-03T09:00:00+05:00"
    }
  ]
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/audience/posts/{post_id}/comments', body: {
  'comments': /* list */
});
```

---

### `POST` `/api/v1/audience/requests/{request_id}/actions` — Request Action

- **Flutter path:** `/audience/requests/{request_id}/actions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `request_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `action` | yes | `String` | enum: `answered`, `undo`, `reopen`; example `answered` |
| `answer_idea_id` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "action": "answered"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/audience/requests/{request_id}/actions', body: {
  'action': /* str */
});
```

---

### `GET` `/api/v1/performance/patterns/{pattern_id}` — Get Pattern

- **Flutter path:** `/performance/patterns/{pattern_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `pattern_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `pattern_id` | yes | `String` | text / UUID / free-form string |
| `root_pattern_id` | yes | `String` | text / UUID / free-form string |
| `parent_id` | yes | `dynamic` | see OpenAPI / live response |
| `definition` | yes | `Map<String, dynamic>` | nested JSON object |
| ↳ `definition.*` | — | nested | fields: `label`, `description`, `feature`, `format`, `metric`, `denominator`, `members` |
| `current_qualification` | yes | `dynamic` | see OpenAPI / live response |

---

### `POST` `/api/v1/performance/patterns/{pattern_id}/lifecycle` — Pattern Lifecycle

- **Flutter path:** `/performance/patterns/{pattern_id}/lifecycle`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `pattern_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `active` | yes | `bool` | example `false` |
| `reason` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "active": false,
  "reason": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `pattern_id` | yes | `String` | text / UUID / free-form string |
| `active` | yes | `bool` | `true` | `false` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/performance/patterns/{pattern_id}/lifecycle', body: {
  'active': /* bool */,
  'reason': /* str */
});
```

---

### `POST` `/api/v1/performance/patterns/{pattern_id}/revise` — Revise Pattern

- **Flutter path:** `/performance/patterns/{pattern_id}/revise`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `pattern_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `label` | yes | `String` | example _required — real value bhejo_ |
| `description` | yes | `String` | example _required — real value bhejo_ |
| `feature` | yes | `String` | enum: `topic`, `hook`, `cta`, `structure`, `format`; example `topic` |
| `format` | yes | `String` | enum: `reel`, `carousel`, `static`, `story`; example `reel` |
| `metric` | yes | `String` | enum: `play_count`, `view_count`, `reach`, `likes_count`, `comments_count`, `saves_count`, `shares_count`, `attributed_follows`, `sales_count`, `subscription_conversions`; example `play_count` |
| `denominator` | yes | `String` | enum: `none`, `frozen_followers`, `reach`, `view_count`, `play_count`; example `none` |
| `members` | yes | `List<dynamic>` | JSON array |
| ↳ `members.*` | — | nested | fields: `publication_id`, `quote` |

<details><summary>Example request body</summary>

```json
{
  "label": "REPLACE_WITH_VALID_VALUE",
  "description": "REPLACE_WITH_VALID_VALUE",
  "feature": "topic",
  "format": "reel",
  "metric": "play_count",
  "denominator": "none",
  "members": [
    {
      "publication_id": "REPLACE_WITH_VALID_VALUE",
      "quote": "REPLACE_WITH_VALID_VALUE"
    }
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `pattern_id` | yes | `String` | text / UUID / free-form string |
| `status` | no | `String` | default `registered_unproven` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/performance/patterns/{pattern_id}/revise', body: {
  'label': /* str */,
  'description': /* str */,
  'feature': /* str */,
  'format': /* str */,
  'metric': /* str */,
  'denominator': /* str */,
  'members': /* list */
});
```

---

## 07 — Influencer and Trend Intelligence

### `POST` `/api/v1/influencers` — Add Influencer

- **Flutter path:** `/influencers`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `username` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "username": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/influencers', body: {
  'username': /* str */
});
```

---

### `GET` `/api/v1/influencers` — Influencers

- **Flutter path:** `/influencers`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `include_inactive` | no | `bool` | default `False` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/influencers');
```

---

### `POST` `/api/v1/influencers/suggest` — Suggest

- **Flutter path:** `/influencers/suggest`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `DELETE` `/api/v1/influencers/{influencer_id}` — Delete Influencer

- **Flutter path:** `/influencers/{influencer_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `influencer_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/influencers/{influencer_id}/analyze` — Analyze Influencer

- **Flutter path:** `/influencers/{influencer_id}/analyze`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `influencer_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `force_refresh` | no | `bool` | default `False` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `PUT` `/api/v1/influencers/selection` — Select Influencers

- **Flutter path:** `/influencers/selection`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `usernames` | yes | `List<String>` | JSON array |

<details><summary>Example request body</summary>

```json
{
  "usernames": [
    "REPLACE_WITH_VALID_VALUE"
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/influencers/selection', body: {
  'usernames': /* list */
});
```

---

### `POST` `/api/v1/trends/refresh` — Refresh Trends

- **Flutter path:** `/trends/refresh`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `hashtags` | yes | `dynamic` | example `['REPLACE_WITH_VALID_VALUE']` |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/trends` — Trends

- **Flutter path:** `/trends`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/trends');
```

---

### `POST` `/api/v1/reignite/families/classify` — Generate Winner Families

- **Flutter path:** `/reignite/families/classify`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `metric` | no | `String` | enum: `likes_count`, `comments_count`, `play_count`, `view_count`, `saves_count`, `shares_count`; default `likes_count` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/reignite/generate` — Reignite Generate

- **Flutter path:** `/reignite/generate`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `winner_id` | yes | `String` | example _required — real value bhejo_ |
| `count` | no | `int` | default `3`; range 1.0…5.0 |
| `objective` | no | `String` | enum: `grow`, `engage`, `both`; default `both` |
| `target` | no | `String` | enum: `regular`, `trial_manual`; default `regular` |
| `family_snapshot_id` | no | `dynamic` | see OpenAPI / live response |
| `family_index` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "winner_id": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/reignite/generate', body: {
  'winner_id': /* str */
});
```

---

### `GET` `/api/v1/reignite/winners` — Reignite Winners

- **Flutter path:** `/reignite/winners`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `days` | no | `int` | default `90` |
| `metric` | no | `String` | default `play_count` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/reignite/winners');
```

---

### `GET` `/api/v1/reignite/families/{snapshot_id}` — Get Winner Families

- **Flutter path:** `/reignite/families/{snapshot_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `snapshot_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `snapshot_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | enum: `classified`, `insufficient_mature_examples` |
| `metric` | yes | `String` | text / UUID / free-form string |
| `checkpoint` | no | `String` | default `d7` |
| `observed_examples` | yes | `int` | whole number |
| `classification` | yes | `Map<String, dynamic>` | nested JSON object |
| ↳ `classification.*` | — | nested | fields: `families`, `ungrouped_reel_ids`, `limitations` |
| `qualification` | yes | `String` | text / UUID / free-form string |

---

## 08 — Recommendation Engine

### `POST` `/api/v1/daily3/generate` — Daily Generate

- **Flutter path:** `/daily3/generate`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/daily3` — Daily View

- **Flutter path:** `/daily3`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `day` | yes | `String` | format `date` |
| `cards` | yes | `List<dynamic>` | JSON array |
| ↳ `cards.*` | — | nested | fields: `idea_id`, `lane`, `format`, `objective`, `content`, `category`, `negative_reframe`, `evidence` |
| `status` | no | `dynamic` | see OpenAPI / live response |
| `complete` | no | `dynamic` | see OpenAPI / live response |
| `provider_user_id` | no | `dynamic` | see OpenAPI / live response |
| `learning_mode_at_selection` | no | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('GET', '/daily3');
```

---

### `GET` `/api/v1/daily3/decisions` — Daily Decisions

- **Flutter path:** `/daily3/decisions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/daily3/decisions');
```

---

### `POST` `/api/v1/stories/daily/generate` — Generate Daily Stories

- **Flutter path:** `/stories/daily/generate`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `count` | no | `int` | enum: `2`, `3`; default `3` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/stories/daily` — Get Daily Stories

- **Flutter path:** `/stories/daily`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/stories/daily');
```

---

### `POST` `/api/v1/audits` — Create Audit

- **Flutter path:** `/audits`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `wait_for_questionnaire` | no | `bool` | default `False` |
| `force_refresh` | no | `bool` | default `False` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `audit_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/audits` — List Audits

- **Flutter path:** `/audits`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `offset` | no | `int` | default `0` |
| `limit` | no | `int` | default `20` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |

**Flutter snippet**

```dart
final res = await api.request('GET', '/audits');
```

---

### `POST` `/api/v1/recommendations` — Recommendations

- **Flutter path:** `/recommendations`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `question` | no | `String` | default `Generate 3 ready-to-shoot reels for me this week`; Creative focus / planning question for the 3 full content ideas |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/audits/{audit_id}` — Get Audit

- **Flutter path:** `/audits/{audit_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `audit_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `steps` | yes | `Map<String, dynamic>` | nested JSON object |
| `warnings` | yes | `List<String>` | JSON array |
| `cost_totals` | yes | `Map<String, dynamic>` | nested JSON object |

---

### `POST` `/api/v1/audits/{audit_id}/cancel` — Cancel

- **Flutter path:** `/audits/{audit_id}/cancel`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `audit_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `steps` | yes | `Map<String, dynamic>` | nested JSON object |
| `warnings` | yes | `List<String>` | JSON array |
| `cost_totals` | yes | `Map<String, dynamic>` | nested JSON object |

---

### `GET` `/api/v1/audits/{audit_id}/export` — Export

- **Flutter path:** `/audits/{audit_id}/export`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `audit_id` | `String` | resource id (UUID / string from list/create response) |

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `format` | no | `String` | enum: `json`, `md`; default `json` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `GET` `/api/v1/audits/{audit_id}/result` — Get Result

- **Flutter path:** `/audits/{audit_id}/result`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `audit_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `audit_id` | yes | `String` | text / UUID / free-form string |
| `audit` | yes | `Map<String, dynamic>` | nested JSON object |
| ↳ `audit.*` | — | nested | fields: `language`, `summary`, `strengths`, `weaknesses`, `opportunities`, `quick_wins`, `30_day_plan`, `influencer_insights`, `content_ideas`, `limitations` |
| `content_idea_ids` | yes | `List<String>` | JSON array |

---

### `GET` `/api/v1/audits/{audit_id}/stream` — Stream

- **Flutter path:** `/audits/{audit_id}/stream`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `audit_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `GET` `/api/v1/content-discovery/{discovery_id}` — Get Discovery

- **Flutter path:** `/content-discovery/{discovery_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `discovery_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/content-ideas/{idea_id}/discovery` — Generate Discovery

- **Flutter path:** `/content-ideas/{idea_id}/discovery`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | range 1.0…None; example `1.0` |
| `confirmed_location` | no | `dynamic` | see OpenAPI / live response |
| `visible_description` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "version": 1.0
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/discovery', body: {
  'version': /* float */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/distribution-support` — Create Distribution Support

- **Flutter path:** `/content-ideas/{idea_id}/distribution-support`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | range 1.0…None; example `1.0` |

<details><summary>Example request body</summary>

```json
{
  "version": 1.0
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/distribution-support', body: {
  'version': /* float */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/story-boosts` — Generate Story Boosts

- **Flutter path:** `/content-ideas/{idea_id}/story-boosts`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | range 1.0…None; example `1.0` |
| `count` | no | `int` | enum: `2`, `3`, `4`; default `3` |

<details><summary>Example request body</summary>

```json
{
  "version": 1.0
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/story-boosts', body: {
  'version': /* float */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/story-support` — Story Support

- **Flutter path:** `/content-ideas/{idea_id}/story-support`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/distribution-support/{support_id}` — Get Distribution Support

- **Flutter path:** `/distribution-support/{support_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `support_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `GET` `/api/v1/story-boosts/{boost_id}` — Get Story Boosts

- **Flutter path:** `/story-boosts/{boost_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `boost_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

## 09 — Idea Development and Iteration

### `POST` `/api/v1/creation` — Create Content

- **Flutter path:** `/creation`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `lane` | no | `String` | enum: `own`, `leader`, `trend`; default `own` |
| `format` | no | `String` | enum: `reel`, `carousel`, `static`; default `reel` |
| `objective` | no | `String` | enum: `grow`, `engage`, `both`; default `both` |
| `brief` | no | `String` | default `` |
| `effort` | no | `String` | enum: `quick`, `standard`, `pro`; default `standard` |
| `series_id` | no | `dynamic` | see OpenAPI / live response |
| `occasion_id` | no | `dynamic` | see OpenAPI / live response |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/ideas/refine-original` — Refine Original

- **Flutter path:** `/ideas/refine-original`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `original` | yes | `String` | example _required — real value bhejo_ |
| `format` | no | `String` | enum: `reel`, `carousel`, `static`; default `reel` |
| `instruction` | no | `String` | default `Improve clarity and execution while preserving the premise` |

<details><summary>Example request body</summary>

```json
{
  "original": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/ideas/refine-original', body: {
  'original': /* str */
});
```

---

### `POST` `/api/v1/format-scoring` — Score Format

- **Flutter path:** `/format-scoring`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `objective` | no | `String` | default `reach` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `GET` `/api/v1/steering-chips` — Chips

- **Flutter path:** `/steering-chips`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `element` | no | `String` | default `script` |
| `idea_id` | no | `String` | text / UUID / free-form string |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/steering-chips');
```

---

### `POST` `/api/v1/steering-preferences` — Steering Preference

- **Flutter path:** `/steering-preferences`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `element` | yes | `String` | example _required — real value bhejo_ |
| `chip` | yes | `String` | example _required — real value bhejo_ |
| `action` | yes | `String` | enum: `accept`, `ignore`, `clear`; example `accept` |

<details><summary>Example request body</summary>

```json
{
  "element": "REPLACE_WITH_VALID_VALUE",
  "chip": "REPLACE_WITH_VALID_VALUE",
  "action": "accept"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/steering-preferences', body: {
  'element': /* str */,
  'chip': /* str */,
  'action': /* str */
});
```

---

### `GET` `/api/v1/steering-preferences/suggestions` — Steering Suggestions

- **Flutter path:** `/steering-preferences/suggestions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/steering-preferences/suggestions');
```

---

### `PATCH` `/api/v1/content-ideas/{idea_id}` — Edit

- **Flutter path:** `/content-ideas/{idea_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 1.0…None; example `1.0` |
| `changes` | yes | `Map<String, dynamic>` | nested JSON object |
| `unlock` | no | `List<String>` | JSON array |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 1.0,
  "changes": {}
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('PATCH', '/content-ideas/{idea_id}', body: {
  'expected_version': /* float */,
  'changes': /* dict */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/actions` — Action

- **Flutter path:** `/content-ideas/{idea_id}/actions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `action` | yes | `String` | enum: `use`, `save`, `not_for_me`, `not_now`, `archive`, `restore`, `in_development`, `ready_to_film`, `ready_to_post`; example `use` |

<details><summary>Example request body</summary>

```json
{
  "action": "use"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/actions', body: {
  'action': /* str */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/hook-selection` — Select Hook

- **Flutter path:** `/content-ideas/{idea_id}/hook-selection`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 1.0…None; example `1.0` |
| `option` | yes | `int` | range 0.0…2.0; example `0.0` |
| `unlock` | no | `List<String>` | JSON array |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 1.0,
  "option": 0.0
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/hook-selection', body: {
  'expected_version': /* float */,
  'option': /* float */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/iterate` — Iterate

- **Flutter path:** `/content-ideas/{idea_id}/iterate`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 1.0…None; example `1.0` |
| `instruction` | no | `String` | default `` |
| `voice_transcript` | no | `String` | default `` |
| `chips` | no | `List<String>` | JSON array |
| `fields` | no | `List<String>` | JSON array |
| `clarification` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 1.0
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/iterate', body: {
  'expected_version': /* float */
});
```

---

### `PUT` `/api/v1/content-ideas/{idea_id}/locks` — Locks

- **Flutter path:** `/content-ideas/{idea_id}/locks`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 1.0…None; example `1.0` |
| `fields` | yes | `List<String>` | JSON array |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 1.0,
  "fields": [
    "REPLACE_WITH_VALID_VALUE"
  ]
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('PUT', '/content-ideas/{idea_id}/locks', body: {
  'expected_version': /* float */,
  'fields': /* list */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/merge` — Merge

- **Flutter path:** `/content-ideas/{idea_id}/merge`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 1.0…None; example `1.0` |
| `selections` | yes | `Map<String, dynamic>` | nested JSON object |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 1.0,
  "selections": {}
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/merge', body: {
  'expected_version': /* float */,
  'selections': /* dict */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/regenerate` — Regenerate

- **Flutter path:** `/content-ideas/{idea_id}/regenerate`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `instruction` | no | `String` | default `Create a fresh variation` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/content-ideas/{idea_id}/restore` — Restore Idea

- **Flutter path:** `/content-ideas/{idea_id}/restore`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 1.0…None; example `1.0` |
| `restore_version` | yes | `int` | range 1.0…None; example `1.0` |
| `unlock` | no | `List<String>` | JSON array |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 1.0,
  "restore_version": 1.0
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/restore', body: {
  'expected_version': /* float */,
  'restore_version': /* float */
});
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/subject-derivative` — Derivative

- **Flutter path:** `/content-ideas/{idea_id}/subject-derivative`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits. Explicitly confirm typed new subjects against the cu...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `expected_version` | yes | `int` | range 1.0…None; example `1.0` |
| `subjects` | yes | `List<dynamic>` | JSON array |
| ↳ `subjects.*` | — | nested | fields: `subject_id`, `kind`, `name` |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true,
  "expected_version": 1.0,
  "subjects": [
    {
      "subject_id": "REPLACE_WITH_VALID_VALUE",
      "kind": "dish",
      "name": "REPLACE_WITH_VALID_VALUE"
    }
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/subject-derivative', body: {
  'confirmed': /* bool */,
  'expected_version': /* float */,
  'subjects': /* list */
});
```

---

### `GET` `/api/v1/content-ideas/{idea_id}/versions` — Versions

- **Flutter path:** `/content-ideas/{idea_id}/versions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

## 10 — Content Planning

### `POST` `/api/v1/strategy/weekly/generate` — Weekly Generate

- **Flutter path:** `/strategy/weekly/generate`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `week_start` | yes | `String` | format `date`; example `2026-11-03` |
| `available_minutes` | yes | `List<int>` | JSON array |
| `goal` | no | `String` | enum: `grow`, `engage`, `both`; default `both` |
| `notes` | no | `String` | default `` |

<details><summary>Example request body</summary>

```json
{
  "week_start": "2026-11-03",
  "available_minutes": [
    1,
    1,
    1,
    1,
    1
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/strategy/weekly/generate', body: {
  'week_start': /* str */,
  'available_minutes': /* list */
});
```

---

### `GET` `/api/v1/strategy/weekly` — Weekly View

- **Flutter path:** `/strategy/weekly`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/strategy/weekly');
```

---

### `GET` `/api/v1/strategy/daily` — Daily Strategy

- **Flutter path:** `/strategy/daily`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/strategy/daily');
```

---

### `GET` `/api/v1/planner/allowance` — Allowance

- **Flutter path:** `/planner/allowance`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/planner/allowance');
```

---

### `POST` `/api/v1/plans` — Create Plan

- **Flutter path:** `/plans`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `start_date` | yes | `String` | format `date`; example `2026-11-03` |
| `end_date` | yes | `String` | format `date`; example `2026-11-03` |
| `publishing_days` | yes | `List<int>` | JSON array |
| `approach` | no | `String` | enum: `batch`, `flexible`; default `batch` |
| `quantities` | yes | `Map<String, dynamic>` | nested JSON object |
| `trend_formats` | no | `List<String>` | enum: `reel`, `carousel`, `static` |
| `platforms` | no | `List<String>` | JSON array |

<details><summary>Example request body</summary>

```json
{
  "start_date": "2026-11-03",
  "end_date": "2026-11-03",
  "publishing_days": [
    1
  ],
  "quantities": {
    "reel": 1,
    "carousel": 1,
    "static": 1
  }
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/plans', body: {
  'start_date': /* str */,
  'end_date': /* str */,
  'publishing_days': /* list */,
  'quantities': /* dict */
});
```

---

### `GET` `/api/v1/plans` — Plans

- **Flutter path:** `/plans`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/plans');
```

---

### `GET` `/api/v1/plans/{plan_id}` — Plan

- **Flutter path:** `/plans/{plan_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `plan_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/plans/{plan_id}/archive` — Archive Plan

- **Flutter path:** `/plans/{plan_id}/archive`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `plan_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `GET` `/api/v1/plans/{plan_id}/batch` — Batch

- **Flutter path:** `/plans/{plan_id}/batch`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `plan_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/plans/{plan_id}/extend` — Extend Plan

- **Flutter path:** `/plans/{plan_id}/extend`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `plan_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `end_date` | yes | `String` | format `date`; example `2026-11-03` |
| `quantities` | yes | `Map<String, dynamic>` | nested JSON object |
| `trend_formats` | no | `List<String>` | enum: `reel`, `carousel`, `static` |

<details><summary>Example request body</summary>

```json
{
  "end_date": "2026-11-03",
  "quantities": {
    "reel": 1,
    "carousel": 1,
    "static": 1
  }
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/plans/{plan_id}/extend', body: {
  'end_date': /* str */,
  'quantities': /* dict */
});
```

---

### `POST` `/api/v1/plans/{plan_id}/generate` — Generate Plan

- **Flutter path:** `/plans/{plan_id}/generate`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `plan_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/calendar` — Calendar

- **Flutter path:** `/calendar`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/calendar');
```

---

### `GET` `/api/v1/content-bank` — Bank

- **Flutter path:** `/content-bank`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `status` | no | `String` | text / UUID / free-form string |
| `format` | no | `String` | text / UUID / free-form string |
| `search` | no | `String` | text / UUID / free-form string |
| `limit` | no | `int` | default `30` |
| `offset` | no | `int` | default `0` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/content-bank');
```

---

### `GET` `/api/v1/occasions` — Occasions

- **Flutter path:** `/occasions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/occasions');
```

---

### `POST` `/api/v1/series` — Create Series

- **Flutter path:** `/series`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `title` | yes | `String` | example _required — real value bhejo_ |
| `premise` | yes | `String` | example _required — real value bhejo_ |
| `episode_titles` | yes | `List<String>` | JSON array |
| `occasion_id` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "title": "REPLACE_WITH_VALID_VALUE",
  "premise": "REPLACE_WITH_VALID_VALUE",
  "episode_titles": [
    "REPLACE_WITH_VALID_VALUE"
  ]
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/series', body: {
  'title': /* str */,
  'premise': /* str */,
  'episode_titles': /* list */
});
```

---

### `GET` `/api/v1/series` — Series List

- **Flutter path:** `/series`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/series');
```

---

### `GET` `/api/v1/content-ideas/{idea_id}/export` — Export Idea

- **Flutter path:** `/content-ideas/{idea_id}/export`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `version` | yes | `int` | example `1` |
| `format` | no | `String` | enum: `json`, `markdown`, `pdf`; default `json` |
| `section` | no | `String` | enum: `full`, `brief`, `script`, `slides`; default `full` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/content-ideas/{idea_id}/schedule` — Schedule

- **Flutter path:** `/content-ideas/{idea_id}/schedule`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `planned_at` | yes | `String` | format `date-time`; example `2026-11-03T09:00:00+05:00` |

<details><summary>Example request body</summary>

```json
{
  "planned_at": "2026-11-03T09:00:00+05:00"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/schedule', body: {
  'planned_at': /* str */
});
```

---

### `POST` `/api/v1/occasions/{occasion_id}/preferences` — Occasion Preference

- **Flutter path:** `/occasions/{occasion_id}/preferences`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `occasion_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `action` | yes | `String` | enum: `follow`, `mute`, `off`, `on`; example `follow` |

<details><summary>Example request body</summary>

```json
{
  "action": "follow"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/occasions/{occasion_id}/preferences', body: {
  'action': /* str */
});
```

---

### `PATCH` `/api/v1/planner/slots/{slot_id}` — Patch Slot

- **Flutter path:** `/planner/slots/{slot_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `slot_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `publish_date` | no | `dynamic` | see OpenAPI / live response |
| `format` | no | `dynamic` | see OpenAPI / live response |
| `platforms` | no | `dynamic` | see OpenAPI / live response |
| `status` | no | `dynamic` | see OpenAPI / live response |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/planner/slots/{slot_id}/generate` — Generate Slot

- **Flutter path:** `/planner/slots/{slot_id}/generate`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `slot_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `evergreen` | no | `bool` | default `False` |
| `replacement` | no | `bool` | default `False` |
| `instruction` | no | `String` | default `` |
| `format` | no | `dynamic` | see OpenAPI / live response |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/series/episodes/{episode_id}/actions` — Episode Action

- **Flutter path:** `/series/episodes/{episode_id}/actions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `episode_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `action` | yes | `String` | enum: `complete`, `undo`, `skip`, `pause`; example `complete` |
| `idea_id` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "action": "complete"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/series/episodes/{episode_id}/actions', body: {
  'action': /* str */
});
```

---

## 11 — Publishing and Performance

### `GET` `/api/v1/publishing/capabilities` — Capabilities

- **Flutter path:** `/publishing/capabilities`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `platform` | yes | `String` | text / UUID / free-form string |
| `capabilities` | yes | `List<dynamic>` | JSON array |
| ↳ `capabilities.*` | — | nested | fields: `name`, `status`, `proof` |
| `missing_is_unproven` | yes | `bool` | `true` | `false` |
| `trial` | yes | `Map<String, dynamic>` | nested JSON object |
| ↳ `trial.*` | — | nested | fields: `account_id`, `feature`, `publish`, `metrics`, `automatic_publishing`, `delivery_mode`, `proof_policy` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/publishing/capabilities');
```

---

### `POST` `/api/v1/publications/match-intents` — Publication Intent

- **Flutter path:** `/publications/match-intents`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use a verified current-account publication. Matching proposes ambiguous candidates without attribution; confirm only an intended exact sav...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `idea_id` | yes | `String` | example _required — real value bhejo_ |
| `version` | yes | `int` | range 1.0…None; example `1.0` |

<details><summary>Example request body</summary>

```json
{
  "idea_id": "REPLACE_WITH_VALID_VALUE",
  "version": 1.0
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `idea_id` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `account_id` | yes | `String` | text / UUID / free-form string |
| `provider_user_id` | yes | `String` | text / UUID / free-form string |
| `expires_at` | yes | `String` | format `date-time` |
| `publication_confirmed` | yes | `bool` | `true` | `false` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/publications/match-intents', body: {
  'idea_id': /* str */,
  'version': /* float */
});
```

---

### `POST` `/api/v1/publications` — Record Publication

- **Flutter path:** `/publications`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `platform_post_id` | yes | `String` | example _required — real value bhejo_ |
| `idea_id` | no | `dynamic` | see OpenAPI / live response |
| `version` | no | `dynamic` | see OpenAPI / live response |
| `origin` | no | `String` | enum: `daily3_untouched`, `daily3_edited`, `creator_refined`, `creator_original`, `unknown`; default `unknown` |
| `published_at` | yes | `String` | format `date-time`; example `2026-11-03T09:00:00+05:00` |

<details><summary>Example request body</summary>

```json
{
  "platform_post_id": "REPLACE_WITH_VALID_VALUE",
  "published_at": "2026-11-03T09:00:00+05:00"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `origin` | yes | `String` | text / UUID / free-form string |
| `verified` | yes | `bool` | `true` | `false` |
| `baseline` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('POST', '/publications', body: {
  'platform_post_id': /* str */,
  'published_at': /* str */
});
```

---

### `GET` `/api/v1/publications` — Publication List

- **Flutter path:** `/publications`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `offset` | no | `int` | default `0` |
| `limit` | no | `int` | default `30` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `origin`, `verified`, `baseline`, `platform_post_id`, `idea_id`, `version`, `published_at` |
| `offset` | yes | `int` | whole number |
| `limit` | yes | `int` | whole number |

**Flutter snippet**

```dart
final res = await api.request('GET', '/publications');
```

---

### `PATCH` `/api/v1/publications/{publication_id}/attribution` — Correct Publication Attribution

- **Flutter path:** `/publications/{publication_id}/attribution`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use a verified current-account publication. Matching proposes ambiguous candidates without attribution; confirm only an intended exact sav...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `idea_id` | no | `dynamic` | see OpenAPI / live response |
| `version` | no | `dynamic` | see OpenAPI / live response |
| `origin` | no | `String` | enum: `creator_original`, `unknown`; default `unknown` |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `idea_id` | yes | `dynamic` | see OpenAPI / live response |
| `version` | yes | `dynamic` | see OpenAPI / live response |
| `origin` | yes | `String` | text / UUID / free-form string |
| `verified` | yes | `bool` | `true` | `false` |
| `issued_reports_rewritten` | yes | `bool` | `true` | `false` |

**Flutter snippet**

```dart
final res = await api.request('PATCH', '/publications/{publication_id}/attribution', body: {
  'confirmed': /* bool */
});
```

---

### `GET` `/api/v1/publications/{publication_id}/baseline` — Publication Baseline

- **Flutter path:** `/publications/{publication_id}/baseline`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `publication_id` | yes | `String` | text / UUID / free-form string |
| `frozen_at_publication` | yes | `Map<String, dynamic>` | nested JSON object |
| `available_checkpoints` | yes | `List<String>` | JSON array |
| `historical_reconstruction` | yes | `bool` | `true` | `false` |
| `causal_uplift_claim` | yes | `bool` | `true` | `false` |

---

### `POST` `/api/v1/publications/{publication_id}/match` — Publication Match

- **Flutter path:** `/publications/{publication_id}/match`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use a verified current-account publication. Matching proposes ambiguous candidates without attribution; confirm only an intended exact sav...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirm_inference` | no | `bool` | default `False` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `publication_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `candidates` | yes | `List<Map<String, dynamic>>` | JSON array |
| `selected` | no | `dynamic` | see OpenAPI / live response |
| `thresholds` | yes | `Map<String, dynamic>` | nested JSON object |

---

### `POST` `/api/v1/publications/{publication_id}/observations` — Record Observation

- **Flutter path:** `/publications/{publication_id}/observations`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `checkpoint` | yes | `String` | enum: `early`, `d7`, `d28`; example `early` |
| `observed_at` | yes | `String` | format `date-time`; example `2026-11-03T09:00:00+05:00` |
| `metrics` | yes | `Map<String, dynamic>` | nested JSON object |

<details><summary>Example request body</summary>

```json
{
  "checkpoint": "early",
  "observed_at": "2026-11-03T09:00:00+05:00",
  "metrics": {}
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `checkpoint` | yes | `String` | text / UUID / free-form string |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('POST', '/publications/{publication_id}/observations', body: {
  'checkpoint': /* str */,
  'observed_at': /* str */,
  'metrics': /* dict */
});
```

---

### `GET` `/api/v1/publications/{publication_id}/observations` — Publication Observations

- **Flutter path:** `/publications/{publication_id}/observations`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `publication_id` | yes | `String` | text / UUID / free-form string |
| `baseline` | yes | `Map<String, dynamic>` | nested JSON object |
| `observations` | yes | `List<dynamic>` | JSON array |
| ↳ `observations.*` | — | nested | fields: `id`, `checkpoint`, `observed_at`, `metrics`, `provenance`, `mature`, `learning_eligible` |

---

### `POST` `/api/v1/publications/{publication_id}/refresh-metrics` — Refresh Publication Metrics

- **Flutter path:** `/publications/{publication_id}/refresh-metrics`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `GET` `/api/v1/publishing/jobs` — Jobs

- **Flutter path:** `/publishing/jobs`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `idea_id`, `version`, `status`, `scheduled_at`, `error`, `platform_post_id` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/publishing/jobs');
```

---

### `POST` `/api/v1/performance/publications/{publication_id}/normalize` — Normalize Post

- **Flutter path:** `/performance/publications/{publication_id}/normalize`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `checkpoint` | no | `String` | enum: `d7`, `d28`; default `d7` |
| `metric` | no | `String` | enum: `play_count`, `view_count`, `reach`, `likes_count`, `comments_count`, `saves_count`, `shares_count`, `attributed_follows`, `sales_count`, `subscription_conversions`; default `likes_count` |
| `denominator` | no | `String` | enum: `none`, `frozen_followers`, `reach`, `view_count`, `play_count`; default `none` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `publication_id` | yes | `String` | text / UUID / free-form string |
| `checkpoint` | yes | `String` | text / UUID / free-form string |
| `metric` | yes | `String` | text / UUID / free-form string |
| `denominator` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | enum: `available`, `unavailable` |
| `observed_value` | no | `dynamic` | see OpenAPI / live response |
| `denominator_value` | no | `dynamic` | see OpenAPI / live response |
| `normalized_value` | no | `dynamic` | see OpenAPI / live response |
| `clipped_value` | no | `dynamic` | see OpenAPI / live response |
| `reference_median` | no | `dynamic` | see OpenAPI / live response |
| `personal_index` | no | `dynamic` | see OpenAPI / live response |
| `collective_percentile` | no | `dynamic` | see OpenAPI / live response |
| `cohort_version` | no | `dynamic` | see OpenAPI / live response |
| `cohort_provenance` | no | `dynamic` | see OpenAPI / live response |
| `reference_sample_count` | no | `int` | default `0` |
| `policy_version` | no | `dynamic` | see OpenAPI / live response |
| `outcome_id` | no | `dynamic` | see OpenAPI / live response |
| `exclusions` | no | `List<String>` | JSON array |
| `causal_uplift_claim` | no | `bool` | default `False` |

---

### `POST` `/api/v1/performance/publications/{publication_id}/success-score` — Score Post

- **Flutter path:** `/performance/publications/{publication_id}/success-score`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `publication_id` | `String` | resource id (UUID / string from list/create response) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `objective` | yes | `String` | enum: `views`, `follower_growth`, `sales`, `brand_deal_fitness`, `subscription_conversion`; example `views` |
| `checkpoint` | no | `String` | enum: `d7`, `d28`; default `d7` |

<details><summary>Example request body</summary>

```json
{
  "objective": "views"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `publication_id` | yes | `String` | text / UUID / free-form string |
| `objective` | yes | `String` | text / UUID / free-form string |
| `format_scoring_objective` | yes | `String` | text / UUID / free-form string |
| `objective_measurement` | yes | `String` | enum: `direct_observed_metric`, `observed_engagement_proxy` |
| `status` | yes | `String` | enum: `available`, `unavailable` |
| `score` | yes | `dynamic` | see OpenAPI / live response |
| `covered_weight` | yes | `double` | number |
| `components` | yes | `List<Map<String, dynamic>>` | JSON array |
| `policy_version` | yes | `dynamic` | see OpenAPI / live response |
| `snapshot_id` | no | `dynamic` | see OpenAPI / live response |
| `score_basis` | no | `String` | default `weighted_observed_cohort_percentile_not_prediction` |
| `exclusions` | yes | `List<String>` | JSON array |

**Flutter snippet**

```dart
final res = await api.request('POST', '/performance/publications/{publication_id}/success-score', body: {
  'objective': /* str */
});
```

---

### `POST` `/api/v1/publishing/ideas/{idea_id}/approve` — Approve

- **Flutter path:** `/publishing/ideas/{idea_id}/approve`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for s...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | range 1.0…None; example `1.0` |
| `approved` | yes | `bool` | example `true` |
| `scheduled_at` | yes | `String` | format `date-time`; example `2026-11-03T09:00:00+05:00` |
| `assets` | yes | `List<dynamic>` | JSON array |
| ↳ `assets.*` | — | nested | fields: `kind`, `url` |
| `mode` | no | `String` | enum: `automatic`, `manual`; default `automatic` |

<details><summary>Example request body</summary>

```json
{
  "version": 1.0,
  "approved": true,
  "scheduled_at": "2026-11-03T09:00:00+05:00",
  "assets": [
    {
      "kind": "image",
      "url": "REPLACE_WITH_VALID_VALUE"
    }
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `scheduled_at` | yes | `String` | format `date-time` |
| `approved_version` | yes | `int` | whole number |
| `mode` | yes | `String` | enum: `manual`, `automatic` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/publishing/ideas/{idea_id}/approve', body: {
  'version': /* float */,
  'approved': /* bool */,
  'scheduled_at': /* str */,
  'assets': /* list */
});
```

---

### `GET` `/api/v1/publishing/jobs/{job_id}` — Job

- **Flutter path:** `/publishing/jobs/{job_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `job_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `idea_id` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `status` | yes | `String` | text / UUID / free-form string |
| `scheduled_at` | yes | `String` | format `date-time` |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

---

### `POST` `/api/v1/publishing/jobs/{job_id}/cancel` — Cancel

- **Flutter path:** `/publishing/jobs/{job_id}/cancel`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Complete creator onboarding and connect the intended Instagram account. Use the job ID returned by initiation; poll its status before reading results.  Idempotency key is retained per saved request for safe ret...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `job_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `submitted` | yes | `bool` | `true` | `false` |

---

## 12 — Learning and Reporting

### `POST` `/api/v1/learning/displays` — Display

- **Flutter path:** `/learning/displays`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Send only after actual card display, using daily_set_id returned by GET daily3; generation is not display.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `daily_set_id` | yes | `String` | example _required — real value bhejo_ |
| `request_key` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "daily_set_id": "REPLACE_WITH_VALID_VALUE",
  "request_key": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `created_at` | yes | `String` | format `date-time` |
| `subject_id` | no | `dynamic` | see OpenAPI / live response |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('POST', '/learning/displays', body: {
  'daily_set_id': /* str */,
  'request_key': /* str */
});
```

---

### `GET` `/api/v1/learning/events` — Events

- **Flutter path:** `/learning/events`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `cursor` | no | `String` | text / UUID / free-form string |
| `limit` | no | `int` | default `50` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `kind`, `created_at`, `subject_id`, `data` |
| `next_cursor` | no | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('GET', '/learning/events');
```

---

### `GET` `/api/v1/memory` — Memories

- **Flutter path:** `/memory`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `offset` | no | `int` | default `0` |
| `limit` | no | `int` | default `50` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/memory');
```

---

### `GET` `/api/v1/memory/summary` — Summary

- **Flutter path:** `/memory/summary`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/memory/summary');
```

---

### `POST` `/api/v1/content-ideas/{idea_id}/feedback` — Feedback

- **Flutter path:** `/content-ideas/{idea_id}/feedback`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Select an owned saved idea and its exact version; fetch version history before edits.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a ...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `idea_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `status` | yes | `String` | enum: `used`, `liked`, `disliked`, `posted`; example `used` |
| `posted_reel_url` | no | `dynamic` | see OpenAPI / live response |
| `note` | no | `String` | default `` |

<details><summary>Example request body</summary>

```json
{
  "status": "used"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/content-ideas/{idea_id}/feedback', body: {
  'status': /* str */
});
```

---

### `PATCH` `/api/v1/memory/{memory_id}` — Update Memory

- **Flutter path:** `/memory/{memory_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `memory_id` | `String` | resource id (UUID / string from list/create response) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `content` | yes | `String` | example _required — real value bhejo_ |
| `importance` | no | `int` | default `3`; range 1.0…5.0 |

<details><summary>Example request body</summary>

```json
{
  "content": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('PATCH', '/memory/{memory_id}', body: {
  'content': /* str */
});
```

---

### `DELETE` `/api/v1/memory/{memory_id}` — Delete Memory

- **Flutter path:** `/memory/{memory_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `memory_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/reports/{kind}` — Issue Report

- **Flutter path:** `/reports/{kind}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `kind` | `String` | UUID string from previous API |

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `start` | yes | `String` | example `2026-11-03` |
| `end` | yes | `String` | example `2026-11-03` |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

## 13 — Brand and Commercial Workflows

### `POST` `/api/v1/commercial/invoices` — Create Invoice

- **Flutter path:** `/commercial/invoices`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `lead_id` | no | `dynamic` | see OpenAPI / live response |
| `currency` | yes | `String` | example _required — real value bhejo_ |
| `due_date` | yes | `String` | format `date`; example `2026-11-03` |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `description`, `quantity`, `unit_minor` |
| `tax_minor` | no | `int` | default `0`; range 0.0…100000000.0 |
| `discount_minor` | no | `int` | default `0`; range 0.0…100000000.0 |
| `creator_billing` | yes | `String` | example _required — real value bhejo_ |
| `brand_billing` | yes | `String` | example _required — real value bhejo_ |
| `payment_terms` | no | `String` | default `` |

<details><summary>Example request body</summary>

```json
{
  "currency": "REPLACE_WITH_VALID_VALUE",
  "due_date": "2026-11-03",
  "items": [
    {
      "description": "REPLACE_WITH_VALID_VALUE",
      "quantity": 1.0,
      "unit_minor": 0.0
    }
  ],
  "creator_billing": "REPLACE_WITH_VALID_VALUE",
  "brand_billing": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/commercial/invoices', body: {
  'currency': /* str */,
  'due_date': /* str */,
  'items': /* list */,
  'creator_billing': /* str */,
  'brand_billing': /* str */
});
```

---

### `GET` `/api/v1/commercial/invoices` — Invoices

- **Flutter path:** `/commercial/invoices`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/commercial/invoices');
```

---

### `POST` `/api/v1/commercial/leads` — Create Lead

- **Flutter path:** `/commercial/leads`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `brand_name` | yes | `String` | example _required — real value bhejo_ |
| `opportunity_type` | yes | `String` | enum: `paid`, `gifted`, `affiliate`, `ambassador`; example `paid` |
| `contact` | no | `String` | default `` |
| `notes` | no | `String` | default `` |
| `currency` | no | `String` | default `GBP` |
| `expected_minor` | no | `int` | default `0`; range 0.0…1000000000.0 |
| `previous_approach_acknowledged` | no | `bool` | default `False` |

<details><summary>Example request body</summary>

```json
{
  "brand_name": "REPLACE_WITH_VALID_VALUE",
  "opportunity_type": "paid"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `stage` | yes | `String` | text / UUID / free-form string |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |
| ↳ `data.*` | — | nested | fields: `brand_name`, `opportunity_type`, `contact`, `notes`, `currency`, `expected_minor`, `previous_approach_acknowledged`, `agreed_minor`, `history`, `outreach` |
| `created_at` | yes | `String` | format `date-time` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/commercial/leads', body: {
  'brand_name': /* str */,
  'opportunity_type': /* str */
});
```

---

### `GET` `/api/v1/commercial/leads` — Leads

- **Flutter path:** `/commercial/leads`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `stage`, `data`, `created_at` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/commercial/leads');
```

---

### `POST` `/api/v1/commercial/missions/weekly` — Create Weekly Mission

- **Flutter path:** `/commercial/missions/weekly`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `week_start` | yes | `String` | format `date`; example `2026-11-09` |
| `missions` | yes | `List<dynamic>` | JSON array |
| ↳ `missions.*` | — | nested | fields: `lead_id`, `idea_id`, `version`, `contextual_post_at`, `contact_on`, `alignment_reason` |

<details><summary>Example request body</summary>

```json
{
  "week_start": "2026-11-09",
  "missions": [
    {
      "lead_id": "{{lead_id}}",
      "idea_id": "{{idea_id}}",
      "version": 1,
      "contextual_post_at": "2026-11-09T09:00:00+05:00",
      "contact_on": "2026-11-10",
      "alignment_reason": "REPLACE_WITH_CREATOR_CONFIRMED_BRAND_AND_CONTENT_ALIGNMENT"
    }
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `mission_plan_id` | yes | `String` | text / UUID / free-form string |
| `week_start` | yes | `String` | format `date` |
| `target_brands` | yes | `int` | whole number |
| `missions` | yes | `List<dynamic>` | JSON array |
| ↳ `missions.*` | — | nested | fields: `lead_id`, `brand_name`, `idea_id`, `version`, `contextual_post_at`, `calendar_post_at`, `contact_on`, `alignment_reason`, `state`, `publication_id`, `warnings` |
| `due_follow_ups` | yes | `List<dynamic>` | JSON array |
| ↳ `due_follow_ups.*` | — | nested | fields: `lead_id`, `brand_name`, `communication_id`, `due_on`, `overdue`, `provenance` |
| `automatically_sent` | no | `bool` | default `False` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/commercial/missions/weekly', body: {
  'week_start': /* str */,
  'missions': /* list */
});
```

---

### `GET` `/api/v1/commercial/missions/weekly` — Weekly Missions

- **Flutter path:** `/commercial/missions/weekly`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `plans` | yes | `List<dynamic>` | JSON array |
| ↳ `plans.*` | — | nested | fields: `mission_plan_id`, `week_start`, `target_brands`, `missions`, `due_follow_ups`, `automatically_sent` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/commercial/missions/weekly');
```

---

### `GET` `/api/v1/commercial/revenue` — Revenue

- **Flutter path:** `/commercial/revenue`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/commercial/revenue');
```

---

### `GET` `/api/v1/commercial/invoices/{invoice_id}` — Invoice

- **Flutter path:** `/commercial/invoices/{invoice_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `invoice_id` | `String` | resource id (UUID / string from list/create response) |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/commercial/invoices/{invoice_id}/actions` — Invoice Action

- **Flutter path:** `/commercial/invoices/{invoice_id}/actions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `invoice_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `action` | yes | `String` | enum: `issue`, `payment`, `refund`, `credit_note`, `cancel`, `write_off`; example `issue` |
| `amount_minor` | no | `dynamic` | see OpenAPI / live response |
| `original_payment_id` | no | `dynamic` | see OpenAPI / live response |
| `note` | no | `String` | default `` |

<details><summary>Example request body</summary>

```json
{
  "action": "issue"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/commercial/invoices/{invoice_id}/actions', body: {
  'action': /* str */
});
```

---

### `POST` `/api/v1/commercial/leads/{lead_id}/campaigns` — Campaign

- **Flutter path:** `/commercial/leads/{lead_id}/campaigns`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `lead_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `title` | yes | `String` | example _required — real value bhejo_ |
| `deliverables` | yes | `List<String>` | JSON array |
| `deadline` | yes | `String` | format `date`; example `2026-11-03` |

<details><summary>Example request body</summary>

```json
{
  "title": "REPLACE_WITH_VALID_VALUE",
  "deliverables": [
    "REPLACE_WITH_VALID_VALUE"
  ],
  "deadline": "2026-11-03"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `lead_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |
| ↳ `data.*` | — | nested | fields: `title`, `deliverables`, `deadline` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/commercial/leads/{lead_id}/campaigns', body: {
  'title': /* str */,
  'deliverables': /* list */,
  'deadline': /* str */
});
```

---

### `POST` `/api/v1/commercial/leads/{lead_id}/communications` — Communication

- **Flutter path:** `/commercial/leads/{lead_id}/communications`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `lead_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `kind` | yes | `String` | enum: `pitch_draft`, `sent`, `response`, `follow_up`, `note`; example `pitch_draft` |
| `channel` | no | `String` | enum: `email`, `dm`, `manual`; default `manual` |
| `text` | yes | `String` | example _required — real value bhejo_ |
| `occurred_on` | yes | `String` | format `date`; example `2026-11-03` |
| `next_action_on` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "kind": "pitch_draft",
  "text": "REPLACE_WITH_VALID_VALUE",
  "occurred_on": "2026-11-03"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `kind` | yes | `String` | enum: `pitch_draft`, `sent`, `response`, `follow_up`, `note` |
| `channel` | no | `String` | enum: `email`, `dm`, `manual`; default `manual` |
| `text` | yes | `String` | text / UUID / free-form string |
| `occurred_on` | yes | `String` | format `date` |
| `next_action_on` | no | `dynamic` | see OpenAPI / live response |
| `id` | yes | `String` | text / UUID / free-form string |
| `provenance` | yes | `String` | text / UUID / free-form string |
| `automatically_sent` | yes | `bool` | `true` | `false` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/commercial/leads/{lead_id}/communications', body: {
  'kind': /* str */,
  'text': /* str */,
  'occurred_on': /* str */
});
```

---

### `POST` `/api/v1/commercial/leads/{lead_id}/pitch` — Pitch

- **Flutter path:** `/commercial/leads/{lead_id}/pitch`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `lead_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `instruction` | no | `String` | default `Draft a concise personalized first approach` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `job_id` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |

---

### `POST` `/api/v1/commercial/leads/{lead_id}/stage` — Stage

- **Flutter path:** `/commercial/leads/{lead_id}/stage`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely new mutation with changed input.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `lead_id` | `String` | resource id (UUID / string from list/create response) |

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `stage` | yes | `String` | enum: `discovered`, `lead`, `pitch_prepared`, `contacted`, `follow_up`, `negotiation`, `agreed`, `campaign`, `delivered`, `completed`, `lost`; example `discovered` |
| `confirmed` | no | `bool` | default `False` |
| `note` | no | `String` | default `` |
| `agreed_minor` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "stage": "discovered"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `stage` | yes | `String` | text / UUID / free-form string |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |
| ↳ `data.*` | — | nested | fields: `brand_name`, `opportunity_type`, `contact`, `notes`, `currency`, `expected_minor`, `previous_approach_acknowledged`, `agreed_minor`, `history`, `outreach` |
| `created_at` | yes | `String` | format `date-time` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/commercial/leads/{lead_id}/stage', body: {
  'stage': /* str */
});
```

---

### `GET` `/api/v1/commercial/missions/weekly/{mission_id}` — Get Weekly Mission

- **Flutter path:** `/commercial/missions/weekly/{mission_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `mission_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `mission_plan_id` | yes | `String` | text / UUID / free-form string |
| `week_start` | yes | `String` | format `date` |
| `target_brands` | yes | `int` | whole number |
| `missions` | yes | `List<dynamic>` | JSON array |
| ↳ `missions.*` | — | nested | fields: `lead_id`, `brand_name`, `idea_id`, `version`, `contextual_post_at`, `calendar_post_at`, `contact_on`, `alignment_reason`, `state`, `publication_id`, `warnings` |
| `due_follow_ups` | yes | `List<dynamic>` | JSON array |
| ↳ `due_follow_ups.*` | — | nested | fields: `lead_id`, `brand_name`, `communication_id`, `due_on`, `overdue`, `provenance` |
| `automatically_sent` | no | `bool` | default `False` |

---

## 14 — Administration

### `GET` `/api/v1/operations/usage` — Own Usage

- **Flutter path:** `/operations/usage`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `days` | no | `int` | default `7` |
| `account_id` | no | `String` | text / UUID / free-form string |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `since` | yes | `String` | format `date-time` |
| `platform` | yes | `String` | text / UUID / free-form string |
| `account_id` | no | `dynamic` | see OpenAPI / live response |
| `measured` | yes | `Map<String, dynamic>` | nested JSON object |
| `truncated` | yes | `bool` | `true` | `false` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/operations/usage');
```

---

### `PUT` `/api/v1/admin/foundations/consent-policy` — Consent Policy

- **Flutter path:** `/admin/foundations/consent-policy`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 0.0…None; example `0.0` |
| `document_reference` | yes | `String` | example _required — real value bhejo_ |
| `processing_notice` | yes | `String` | example _required — real value bhejo_ |
| `collective_learning_notice` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 0.0,
  "document_reference": "REPLACE_WITH_VALID_VALUE",
  "processing_notice": "REPLACE_WITH_VALID_VALUE",
  "collective_learning_notice": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `key` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `value` | yes | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/foundations/consent-policy', body: {
  'expected_version': /* float */,
  'document_reference': /* str */,
  'processing_notice': /* str */,
  'collective_learning_notice': /* str */
});
```

---

### `PUT` `/api/v1/admin/foundations/platform-policies/{platform}` — Policy

- **Flutter path:** `/admin/foundations/platform-policies/{platform}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `platform` | `String` | UUID string from previous API |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 0.0…None; example `0.0` |
| `reference` | yes | `String` | example _required — real value bhejo_ |
| `expires_at` | yes | `String` | format `date-time`; example `2026-11-03T09:00:00+05:00` |
| `rules` | no | `Map<String, dynamic>` | nested JSON object |
| `features` | no | `Map<String, dynamic>` | nested JSON object |
| `required_rules` | no | `Map<String, dynamic>` | nested JSON object |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 0.0,
  "reference": "REPLACE_WITH_VALID_VALUE",
  "expires_at": "2026-11-03T09:00:00+05:00"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `key` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `value` | yes | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/foundations/platform-policies/{platform}', body: {
  'expected_version': /* float */,
  'reference': /* str */,
  'expires_at': /* str */
});
```

---

### `GET` `/api/v1/admin/foundations/adapters` — Adapters

- **Flutter path:** `/admin/foundations/adapters`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `adapters` | yes | `List<Map<String, dynamic>>` | JSON array |
| `routes` | yes | `List<dynamic>` | JSON array |
| ↳ `routes.*` | — | nested | fields: `key`, `version`, `value` |
| `secrets_exposed` | no | `bool` | default `False` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/admin/foundations/adapters');
```

---

### `POST` `/api/v1/admin/foundations/benchmarks/{benchmark_id}/revoke` — Revoke Benchmark

- **Flutter path:** `/admin/foundations/benchmarks/{benchmark_id}/revoke`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `benchmark_id` | `String` | resource id (UUID / string from list/create response) |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `created_at` | yes | `String` | format `date-time` |
| `subject_id` | no | `dynamic` | see OpenAPI / live response |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

---

### `POST` `/api/v1/admin/foundations/benchmarks/{user_id}` — Benchmark

- **Flutter path:** `/admin/foundations/benchmarks/{user_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `user_id` | `String` | resource id (UUID / string from list/create response) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `workload` | yes | `String` | enum: `analysis`, `vision`, `classification`, `brief`, `writing`, `memory`, `embedding`, `transcription`, `acquisition_profile`, `acquisition_reel`, `acquisition_comment`; example `analysis` |
| `candidate` | yes | `String` | example _required — real value bhejo_ |
| `reference` | yes | `String` | example _required — real value bhejo_ |
| `dataset_reference` | yes | `String` | example _required — real value bhejo_ |
| `protocol_reference` | yes | `String` | example _required — real value bhejo_ |
| `sample_count` | yes | `int` | range 1.0…None; example `1.0` |
| `candidate_passes` | yes | `int` | range 0.0…None; example `0.0` |
| `reference_passes` | yes | `int` | range 0.0…None; example `0.0` |
| `minimum_pass_rate` | yes | `double` | range 0.0…1.0; example `0.0` |
| `maximum_regression` | yes | `double` | range 0.0…1.0; example `0.0` |
| `expires_at` | yes | `String` | format `date-time`; example `2026-11-03T09:00:00+05:00` |

<details><summary>Example request body</summary>

```json
{
  "workload": "analysis",
  "candidate": "REPLACE_WITH_VALID_VALUE",
  "reference": "REPLACE_WITH_VALID_VALUE",
  "dataset_reference": "REPLACE_WITH_VALID_VALUE",
  "protocol_reference": "REPLACE_WITH_VALID_VALUE",
  "sample_count": 1.0,
  "candidate_passes": 0.0,
  "reference_passes": 0.0,
  "minimum_pass_rate": 0.0,
  "maximum_regression": 0.0,
  "expires_at": "2026-11-03T09:00:00+05:00"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `created_at` | yes | `String` | format `date-time` |
| `subject_id` | no | `dynamic` | see OpenAPI / live response |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/foundations/benchmarks/{user_id}', body: {
  'workload': /* str */,
  'candidate': /* str */,
  'reference': /* str */,
  'dataset_reference': /* str */,
  'protocol_reference': /* str */,
  'sample_count': /* float */,
  'candidate_passes': /* float */,
  'reference_passes': /* float */,
  'minimum_pass_rate': /* float */,
  'maximum_regression': /* float */,
  'expires_at': /* str */
});
```

---

### `GET` `/api/v1/admin/foundations/benchmarks/{user_id}` — Benchmarks

- **Flutter path:** `/admin/foundations/benchmarks/{user_id}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `user_id` | `String` | resource id (UUID / string from list/create response) |

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `cursor` | no | `String` | text / UUID / free-form string |
| `limit` | no | `int` | default `50` |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `kind`, `created_at`, `subject_id`, `data` |
| `next_cursor` | no | `dynamic` | see OpenAPI / live response |

---

### `PUT` `/api/v1/admin/foundations/routes/{workload}` — Route

- **Flutter path:** `/admin/foundations/routes/{workload}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `workload` | `String` | UUID string from previous API |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 0.0…None; example `0.0` |
| `primary` | yes | `String` | example _required — real value bhejo_ |
| `fallbacks` | no | `List<String>` | JSON array |
| `benchmark_ids` | yes | `List<String>` | JSON array |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 0.0,
  "primary": "REPLACE_WITH_VALID_VALUE",
  "benchmark_ids": [
    "REPLACE_WITH_VALID_VALUE"
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `key` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `value` | yes | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/foundations/routes/{workload}', body: {
  'expected_version': /* float */,
  'primary': /* str */,
  'benchmark_ids': /* list */
});
```

---

### `POST` `/api/v1/admin/foundations/cost-allocations` — Allocate Cost

- **Flutter path:** `/admin/foundations/cost-allocations`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `reference` | yes | `String` | example _required — real value bhejo_ |
| `request_key` | yes | `String` | example _required — real value bhejo_ |
| `cost_usd` | yes | `double` | range 0.0…None; example `0.0` |
| `category` | yes | `String` | enum: `shared_corpus`, `storage`, `infrastructure`, `media`; example `shared_corpus` |
| `allocations` | yes | `List<dynamic>` | JSON array |
| ↳ `allocations.*` | — | nested | fields: `user_id`, `fraction` |

<details><summary>Example request body</summary>

```json
{
  "reference": "REPLACE_WITH_VALID_VALUE",
  "request_key": "REPLACE_WITH_VALID_VALUE",
  "cost_usd": 0.0,
  "category": "shared_corpus",
  "allocations": [
    {
      "user_id": "{{user_id}}",
      "fraction": 1.0
    }
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `reference` | yes | `String` | text / UUID / free-form string |
| `allocated_cost_usd` | yes | `double` | number |
| `allocation_count` | yes | `int` | whole number |
| `replayed` | yes | `bool` | `true` | `false` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/foundations/cost-allocations', body: {
  'reference': /* str */,
  'request_key': /* str */,
  'cost_usd': /* float */,
  'category': /* str */,
  'allocations': /* list */
});
```

---

### `GET` `/api/v1/admin/foundations/usage` — Admin Usage

- **Flutter path:** `/admin/foundations/usage`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `days` | no | `int` | default `7` |
| `user_id` | no | `String` | text / UUID / free-form string |
| `account_id` | no | `String` | text / UUID / free-form string |

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `since` | yes | `String` | format `date-time` |
| `platform` | yes | `String` | text / UUID / free-form string |
| `account_id` | no | `dynamic` | see OpenAPI / live response |
| `measured` | yes | `Map<String, dynamic>` | nested JSON object |
| `truncated` | yes | `bool` | `true` | `false` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/admin/foundations/usage');
```

---

### `PUT` `/api/v1/admin/analysis/speech-policy` — Speech Policy

- **Flutter path:** `/admin/analysis/speech-policy`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `provider` | yes | `String` | enum: `local`, `disabled`; example `local` |
| `model` | no | `String` | enum: `tiny`, `base`, `small`; default `small` |
| `expected_version` | no | `int` | default `0`; range 0.0…None |

<details><summary>Example request body</summary>

```json
{
  "provider": "local"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `provider` | yes | `String` | enum: `local`, `disabled` |
| `model` | no | `String` | enum: `tiny`, `base`, `small`; default `small` |
| `expected_version` | no | `int` | default `0`; range 0.0…None |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/analysis/speech-policy', body: {
  'provider': /* str */
});
```

---

### `POST` `/api/v1/admin/analysis/gold-sets` — Gold

- **Flutter path:** `/admin/analysis/gold-sets`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely n...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `name` | yes | `String` | example _required — real value bhejo_ |
| `revision` | yes | `String` | example _required — real value bhejo_ |
| `provenance` | yes | `String` | example _required — real value bhejo_ |
| `authorized_for_evaluation` | yes | `bool` | example `true` |
| `cases` | yes | `List<dynamic>` | JSON array |
| ↳ `cases.*` | — | nested | fields: `case_id`, `schema_name`, `source`, `expected` |

<details><summary>Example request body</summary>

```json
{
  "name": "REPLACE_WITH_VALID_VALUE",
  "revision": "REPLACE_WITH_VALID_VALUE",
  "provenance": "REPLACE_WITH_VALID_VALUE",
  "authorized_for_evaluation": true,
  "cases": [
    {
      "case_id": "REPLACE_WITH_VALID_VALUE",
      "schema_name": "speech",
      "source": {},
      "expected": {}
    }
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/analysis/gold-sets', body: {
  'name': /* str */,
  'revision': /* str */,
  'provenance': /* str */,
  'authorized_for_evaluation': /* bool */,
  'cases': /* list */
});
```

---

### `POST` `/api/v1/admin/analysis/evaluations` — Evaluation

- **Flutter path:** `/admin/analysis/evaluations`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.  Idempotency key is retained per saved request for safe retries. Clear request_key_<request ID> in the environment before a genuinely n...

**Extra headers**

| Key | Example / notes |
| --- | --- |
| `Idempotency-Key` | `{{idempotency_key}}` (Postman env var — Flutter mein apni value set karo) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `gold_id` | yes | `String` | example _required — real value bhejo_ |
| `model` | yes | `String` | example _required — real value bhejo_ |
| `prompt_revision` | yes | `String` | example _required — real value bhejo_ |
| `predictions` | yes | `Map<String, dynamic>` | nested JSON object |
| `baseline_evaluation_id` | no | `dynamic` | see OpenAPI / live response |
| `permitted_exact_match_drop` | no | `double` | default `0`; range 0.0…1.0 |

<details><summary>Example request body</summary>

```json
{
  "gold_id": "REPLACE_WITH_VALID_VALUE",
  "model": "REPLACE_WITH_VALID_VALUE",
  "prompt_revision": "REPLACE_WITH_VALID_VALUE",
  "predictions": {}
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `id` | yes | `String` | text / UUID / free-form string |
| `kind` | yes | `String` | text / UUID / free-form string |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/analysis/evaluations', body: {
  'gold_id': /* str */,
  'model': /* str */,
  'prompt_revision': /* str */,
  'predictions': /* dict */
});
```

---

### `GET` `/api/v1/admin/analysis/evaluations` — Evaluations

- **Flutter path:** `/admin/analysis/evaluations`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `items` | yes | `List<dynamic>` | JSON array |
| ↳ `items.*` | — | nested | fields: `id`, `kind`, `data` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/admin/analysis/evaluations');
```

---

### `PUT` `/api/v1/admin/identity/risk-policy` — Policy

- **Flutter path:** `/admin/identity/risk-policy`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 0.0…None; example `0.0` |
| `profiles` | no | `Map<String, dynamic>` | nested JSON object |
| `overlays` | no | `Map<String, dynamic>` | nested JSON object |
| `prohibited_phrases` | no | `Map<String, dynamic>` | nested JSON object |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 0.0
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `data` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/identity/risk-policy', body: {
  'expected_version': /* float */
});
```

---

### `PUT` `/api/v1/admin/capabilities` — Set Capability

- **Flutter path:** `/admin/capabilities`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `user_id` | yes | `String` | example _required — real value bhejo_ |
| `name` | yes | `String` | enum: `media`, `metrics`, `comments`, `stories`, `leader`, `trend`, `publish_reel`, `publish_carousel`, `publish_static`, `trial_feature`, `trial_publish`, `trial_metrics`; example `media` |
| `status` | yes | `String` | enum: `proven`, `unproven`, `blocked`; example `proven` |
| `proof_reference` | yes | `String` | example _required — real value bhejo_ |
| `max_items` | no | `dynamic` | see OpenAPI / live response |
| `account_id` | no | `dynamic` | Required for proven Trial flags; use the current connected account ID. Each flag requires its own platform proof. |

<details><summary>Example request body</summary>

```json
{
  "user_id": "REPLACE_WITH_VALID_VALUE",
  "name": "media",
  "status": "proven",
  "proof_reference": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `name` | yes | `String` | text / UUID / free-form string |
| `status` | yes | `String` | text / UUID / free-form string |
| `proof` | yes | `Map<String, dynamic>` | nested JSON object |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/capabilities', body: {
  'user_id': /* str */,
  'name': /* str */,
  'status': /* str */,
  'proof_reference': /* str */
});
```

---

### `PUT` `/api/v1/admin/entitlements` — Set Entitlement

- **Flutter path:** `/admin/entitlements`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `user_id` | yes | `String` | example _required — real value bhejo_ |
| `plan_key` | yes | `String` | example _required — real value bhejo_ |
| `features` | yes | `List<String>` | JSON array |
| `expires_at` | no | `dynamic` | see OpenAPI / live response |

<details><summary>Example request body</summary>

```json
{
  "user_id": "REPLACE_WITH_VALID_VALUE",
  "plan_key": "REPLACE_WITH_VALID_VALUE",
  "features": [
    "REPLACE_WITH_VALID_VALUE"
  ]
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/entitlements', body: {
  'user_id': /* str */,
  'plan_key': /* str */,
  'features': /* list */
});
```

---

### `POST` `/api/v1/admin/evaluation/blind` — Blind Evaluation

- **Flutter path:** `/admin/evaluation/blind`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `GET` `/api/v1/admin/foundations/deletion-queue` — Deletion Queue

- **Flutter path:** `/admin/foundations/deletion-queue`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `pending_assets` | yes | `int` | whole number |
| `oldest_created_at` | yes | `dynamic` | see OpenAPI / live response |
| `maximum_attempts` | yes | `int` | whole number |

**Flutter snippet**

```dart
final res = await api.request('GET', '/admin/foundations/deletion-queue');
```

---

### `POST` `/api/v1/admin/foundations/deletion-queue/retry` — Retry Deletions

- **Flutter path:** `/admin/foundations/deletion-queue/retry`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes. Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds an...

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `pending_assets` | yes | `int` | whole number |
| `oldest_created_at` | yes | `dynamic` | see OpenAPI / live response |
| `maximum_attempts` | yes | `int` | whole number |

---

### `POST` `/api/v1/admin/occasions` — Create Occasion

- **Flutter path:** `/admin/occasions`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `title` | yes | `String` | example _required — real value bhejo_ |
| `start_date` | yes | `String` | format `date`; example `2026-11-03` |
| `end_date` | yes | `String` | format `date`; example `2026-11-03` |
| `countries` | no | `List<String>` | JSON array |
| `languages` | no | `List<String>` | JSON array |
| `confirmed` | yes | `bool` | example `false` |
| `sensitive` | no | `bool` | default `False` |
| `source_url` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "title": "REPLACE_WITH_VALID_VALUE",
  "start_date": "2026-11-03",
  "end_date": "2026-11-03",
  "confirmed": false,
  "source_url": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/occasions', body: {
  'title': /* str */,
  'start_date': /* str */,
  'end_date': /* str */,
  'confirmed': /* bool */,
  'source_url': /* str */
});
```

---

### `GET` `/api/v1/admin/operations` — Operations

- **Flutter path:** `/admin/operations`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `days` | no | `int` | default `7` |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('GET', '/admin/operations');
```

---

### `POST` `/api/v1/admin/performance/cohorts` — Create Cohort

- **Flutter path:** `/admin/performance/cohorts`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `platform` | no | `String` | default `instagram` |
| `format` | yes | `String` | enum: `reel`, `carousel`, `static`, `story`; example `reel` |
| `metric` | yes | `String` | enum: `play_count`, `view_count`, `reach`, `likes_count`, `comments_count`, `saves_count`, `shares_count`, `attributed_follows`, `sales_count`, `subscription_conversions`; example `play_count` |
| `denominator` | yes | `String` | enum: `none`, `frozen_followers`, `reach`, `view_count`, `play_count`; example `none` |
| `metric_definition` | yes | `String` | example `meta-native-counters-v1` |
| `access_authorized` | yes | `bool` | example `true` |
| `access_reference` | yes | `String` | example _required — real value bhejo_ |
| `expires_at` | yes | `String` | format `date-time`; example `2026-11-03T09:00:00+05:00` |
| `observations` | yes | `List<dynamic>` | JSON array |
| ↳ `observations.*` | — | nested | fields: `creator_key`, `source_id`, `published_at`, `observed_at`, `value`, `denominator_value`, `denominator_observed_at` |
| `contributor_user_ids` | no | `List<String>` | JSON array |

<details><summary>Example request body</summary>

```json
{
  "format": "reel",
  "metric": "play_count",
  "denominator": "none",
  "metric_definition": "meta-native-counters-v1",
  "access_authorized": true,
  "access_reference": "REPLACE_WITH_VALID_VALUE",
  "expires_at": "2026-11-03T09:00:00+05:00",
  "observations": [
    {
      "creator_key": "REPLACE_WITH_VALID_VALUE",
      "source_id": "REPLACE_WITH_VALID_VALUE",
      "published_at": "2026-11-03T09:00:00+05:00",
      "observed_at": "2026-11-03T09:00:00+05:00",
      "value": 0.0
    },
    {
      "creator_key": "REPLACE_WITH_VALID_VALUE",
      "source_id": "REPLACE_WITH_VALID_VALUE",
      "published_at": "2026-11-03T09:00:00+05:00",
      "observed_at": "2026-11-03T09:00:00+05:00",
      "value": 0.0
    },
    {
      "creator_key": "REPLACE_WITH_VALID_VALUE",
      "source_id": "REPLACE_WITH_VALID_VALUE",
      "published_at": "2026-11-03T09:00:00+05:00",
      "observed_at": "2026-11-03T09:00:00+05:00",
      "value": 0.0
    }
  ]
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `key` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `creators` | yes | `int` | whole number |
| `included_posts` | yes | `int` | whole number |
| `capped_posts` | yes | `int` | whole number |
| `breakpoints` | yes | `Map<String, dynamic>` | nested JSON object |
| `serving_authorized_until` | yes | `String` | format `date-time` |
| `provenance` | no | `String` | default `admin_recorded_authorized_import` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/performance/cohorts', body: {
  'format': /* str */,
  'metric': /* str */,
  'denominator': /* str */,
  'metric_definition': /* str */,
  'access_authorized': /* bool */,
  'access_reference': /* str */,
  'expires_at': /* str */,
  'observations': /* list */
});
```

---

### `PUT` `/api/v1/admin/performance/learning-policy` — Put Learning Policy

- **Flutter path:** `/admin/performance/learning-policy`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `approved` | yes | `bool` | example `true` |
| `approval_reference` | yes | `String` | example _required — real value bhejo_ |
| `expires_at` | yes | `String` | format `date-time`; example `2026-11-03T09:00:00+05:00` |
| `minimum_positive_clusters` | yes | `int` | range 3.0…50.0; example `3.0` |
| `minimum_negative_clusters` | yes | `int` | range 1.0…50.0; example `1.0` |
| `negative_max_percentile` | yes | `double` | range 0.0…None; example `0.0` |
| `maximum_evidence_age_days` | yes | `int` | range 8.0…730.0; example `8.0` |
| `repeat_similarity_threshold` | yes | `double` | range None…1.0; example `1` |
| `blended_enter` | yes | `int` | range 1.0…100.0; example `1.0` |
| `blended_exit` | yes | `int` | range 0.0…100.0; example `0.0` |
| `own_enter` | yes | `int` | range 2.0…100.0; example `2.0` |
| `own_exit` | yes | `int` | range 1.0…100.0; example `1.0` |
| `transition_observations` | yes | `int` | range 1.0…20.0; example `1.0` |
| `blended_prior_weight` | yes | `double` | example `1` |
| `own_prior_weight` | yes | `double` | range None…1.0; example `1` |
| `classifier_models` | yes | `List<String>` | JSON array |
| `classifier_prompt_version` | yes | `String` | example _required — real value bhejo_ |
| `classifier_validation_reference` | yes | `String` | example _required — real value bhejo_ |
| `mode_evidence_rule` | yes | `String` | example `disjoint_qualified_source_sets` |
| `mode_observation_unit` | yes | `String` | example `creator_local_day_or_changed_qualified_evidence` |

<details><summary>Example request body</summary>

```json
{
  "approved": true,
  "approval_reference": "REPLACE_WITH_VALID_VALUE",
  "expires_at": "2026-11-03T09:00:00+05:00",
  "minimum_positive_clusters": 3.0,
  "minimum_negative_clusters": 1.0,
  "negative_max_percentile": 0.0,
  "maximum_evidence_age_days": 8.0,
  "repeat_similarity_threshold": 1,
  "blended_enter": 1.0,
  "blended_exit": 0.0,
  "own_enter": 2.0,
  "own_exit": 1.0,
  "transition_observations": 1.0,
  "blended_prior_weight": 1,
  "own_prior_weight": 1,
  "classifier_models": [
    "REPLACE_WITH_VALID_VALUE"
  ],
  "classifier_prompt_version": "REPLACE_WITH_VALID_VALUE",
  "classifier_validation_reference": "REPLACE_WITH_VALID_VALUE",
  "mode_evidence_rule": "disjoint_qualified_source_sets",
  "mode_observation_unit": "creator_local_day_or_changed_qualified_evidence"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | whole number |
| `active` | yes | `bool` | `true` | `false` |
| `policy` | yes | `dynamic` | see OpenAPI / live response |
| `current_prompt_version` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/performance/learning-policy', body: {
  'approved': /* bool */,
  'approval_reference': /* str */,
  'expires_at': /* str */,
  'minimum_positive_clusters': /* float */,
  'minimum_negative_clusters': /* float */,
  'negative_max_percentile': /* float */,
  'maximum_evidence_age_days': /* float */,
  'repeat_similarity_threshold': /* int */,
  'blended_enter': /* float */,
  'blended_exit': /* float */,
  'own_enter': /* float */,
  'own_exit': /* float */
});
```

---

### `GET` `/api/v1/admin/performance/learning-policy` — Get Learning Policy

- **Flutter path:** `/admin/performance/learning-policy`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | whole number |
| `active` | yes | `bool` | `true` | `false` |
| `policy` | yes | `dynamic` | see OpenAPI / live response |
| `current_prompt_version` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('GET', '/admin/performance/learning-policy');
```

---

### `POST` `/api/v1/admin/performance/learning-policy/revoke` — Revoke Learning Policy

- **Flutter path:** `/admin/performance/learning-policy/revoke`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `reason` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true,
  "reason": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `key` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `active` | no | `bool` | default `False` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/performance/learning-policy/revoke', body: {
  'confirmed': /* bool */,
  'reason': /* str */
});
```

---

### `PUT` `/api/v1/admin/performance/policy` — Set Policy

- **Flutter path:** `/admin/performance/policy`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.  Structural example only: replace all thresholds, weights, expiry and approval reference with the approved product policy. No policy is...

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `approved` | yes | `bool` | example `true` |
| `approval_reference` | yes | `String` | example _required — real value bhejo_ |
| `expires_at` | yes | `String` | format `date-time`; example `2026-11-03T09:00:00+05:00` |
| `winsor_lower` | yes | `double` | range 0.0…None; example `0.0` |
| `winsor_upper` | yes | `double` | range None…1.0; example `1` |
| `minimum_reference_posts` | yes | `int` | range 3.0…50.0; example `3.0` |
| `minimum_cohort_creators` | yes | `int` | range 3.0…10000.0; example `3.0` |
| `maximum_posts_per_creator` | yes | `int` | range 1.0…100.0; example `3.0` |
| `minimum_own_posts` | yes | `int` | range 3.0…500.0; example `3.0` |
| `maximum_follower_snapshot_age_hours` | yes | `double` | range None…8760.0; example `1` |
| `minimum_objective_weight_coverage` | yes | `double` | range None…1.0; example `1` |
| `objectives` | yes | `Map<String, dynamic>` | nested JSON object |

<details><summary>Example request body</summary>

```json
{
  "approved": true,
  "approval_reference": "REPLACE_WITH_VALID_VALUE",
  "expires_at": "2026-11-03T09:00:00+05:00",
  "winsor_lower": 0.0,
  "winsor_upper": 1,
  "minimum_reference_posts": 3.0,
  "minimum_cohort_creators": 3.0,
  "maximum_posts_per_creator": 3.0,
  "minimum_own_posts": 3.0,
  "maximum_follower_snapshot_age_hours": 1,
  "minimum_objective_weight_coverage": 1,
  "objectives": {
    "views": [
      {
        "metric": "play_count",
        "denominator": "none",
        "weight": 1
      }
    ],
    "follower_growth": [
      {
        "metric": "attributed_follows",
        "denominator": "none",
        "weight": 1
      }
    ],
    "sales": [
      {
        "metric": "sales_count",
        "denominator": "none",
        "weight": 1
      }
    ],
    "brand_deal_fitness": [
      {
        "metric": "comments_count",
        "denominator": "none",
        "weight": 1
      }
    ],
    "subscription_conversion": [
      {
        "metric": "subscription_conversions",
        "denominator": "none",
        "weight": 1
      }
    ]
  }
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | whole number |
| `active` | yes | `bool` | `true` | `false` |
| `policy` | yes | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/performance/policy', body: {
  'approved': /* bool */,
  'approval_reference': /* str */,
  'expires_at': /* str */,
  'winsor_lower': /* float */,
  'winsor_upper': /* int */,
  'minimum_reference_posts': /* float */,
  'minimum_cohort_creators': /* float */,
  'maximum_posts_per_creator': /* float */,
  'minimum_own_posts': /* float */,
  'maximum_follower_snapshot_age_hours': /* int */,
  'minimum_objective_weight_coverage': /* int */,
  'objectives': /* dict */
});
```

---

### `GET` `/api/v1/admin/performance/policy` — Get Policy

- **Flutter path:** `/admin/performance/policy`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `version` | yes | `int` | whole number |
| `active` | yes | `bool` | `true` | `false` |
| `policy` | yes | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('GET', '/admin/performance/policy');
```

---

### `POST` `/api/v1/admin/performance/policy/revoke` — Revoke Policy

- **Flutter path:** `/admin/performance/policy/revoke`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `reason` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true,
  "reason": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `key` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `active` | no | `bool` | default `False` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/performance/policy/revoke', body: {
  'confirmed': /* bool */,
  'reason': /* str */
});
```

---

### `GET` `/api/v1/engine/platform-policy` — Get Policy

- **Flutter path:** `/engine/platform-policy`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `key` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `value` | yes | `dynamic` | see OpenAPI / live response |

**Flutter snippet**

```dart
final res = await api.request('GET', '/engine/platform-policy');
```

---

### `GET` `/health` — Health

- **Flutter path:** `/health`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `status` | yes | `String` | enum: `ok`, `ready` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/health');
```

---

### `GET` `/ready` — Ready

- **Flutter path:** `/ready`
- **Auth:** No auth
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `status` | yes | `String` | enum: `ok`, `ready` |

**Flutter snippet**

```dart
final res = await api.request('GET', '/ready');
```

---

### `PUT` `/api/v1/admin/configuration/{key}` — Put Configuration

- **Flutter path:** `/admin/configuration/{key}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `key` | `String` | UUID string from previous API |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `expected_version` | yes | `int` | range 0.0…None; example `0.0` |
| `value` | yes | `Map<String, dynamic>` | nested JSON object |

<details><summary>Example request body</summary>

```json
{
  "expected_version": 0.0,
  "value": {}
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('PUT', '/admin/configuration/{key}', body: {
  'expected_version': /* float */,
  'value': /* dict */
});
```

---

### `GET` `/api/v1/admin/configuration/{key}` — Get Configuration

- **Flutter path:** `/admin/configuration/{key}`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `key` | `String` | UUID string from previous API |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

### `POST` `/api/v1/admin/instagram/{user_id}/analysis-migrations` — Migrate Analysis

- **Flutter path:** `/admin/instagram/{user_id}/analysis-migrations`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `user_id` | `String` | resource id (UUID / string from list/create response) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `target_revision` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "target_revision": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `queued` | yes | `int` | whole number |
| `target_revision` | yes | `String` | text / UUID / free-form string |

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/instagram/{user_id}/analysis-migrations', body: {
  'target_revision': /* str */
});
```

---

### `POST` `/api/v1/admin/performance/cohorts/{cohort_key}/revoke` — Revoke Cohort

- **Flutter path:** `/admin/performance/cohorts/{cohort_key}/revoke`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `cohort_key` | `String` | UUID string from previous API |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `confirmed` | yes | `bool` | example `true` |
| `reason` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "confirmed": true,
  "reason": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

**Response body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `key` | yes | `String` | text / UUID / free-form string |
| `version` | yes | `int` | whole number |
| `active` | no | `bool` | default `False` |

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/performance/cohorts/{cohort_key}/revoke', body: {
  'confirmed': /* bool */,
  'reason': /* str */
});
```

---

### `POST` `/api/v1/admin/trends/{evidence_id}/qualify` — Qualify Trend

- **Flutter path:** `/admin/trends/{evidence_id}/qualify`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `evidence_id` | `String` | resource id (UUID / string from list/create response) |

**Request body (JSON)**

| Key | Required | Dart type | Possible / example values |
| --- | --- | --- | --- |
| `supporting_ids` | yes | `List<String>` | JSON array |
| `niche_relevance_verified` | yes | `bool` | example `false` |
| `saturation` | yes | `String` | enum: `rising`, `stable`, `declining`, `saturated`, `unknown`; example `rising` |
| `review_note` | yes | `String` | example _required — real value bhejo_ |

<details><summary>Example request body</summary>

```json
{
  "supporting_ids": [
    "REPLACE_WITH_VALID_VALUE",
    "REPLACE_WITH_VALID_VALUE",
    "REPLACE_WITH_VALID_VALUE"
  ],
  "niche_relevance_verified": false,
  "saturation": "rising",
  "review_note": "REPLACE_WITH_VALID_VALUE"
}
```

</details>

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

**Flutter snippet**

```dart
final res = await api.request('POST', '/admin/trends/{evidence_id}/qualify', body: {
  'supporting_ids': /* list */,
  'niche_relevance_verified': /* bool */,
  'saturation': /* str */,
  'review_note': /* str */
});
```

---

### `PUT` `/api/v1/admin/users/{user_id}/role` — Set User Role

- **Flutter path:** `/admin/users/{user_id}/role`
- **Auth:** Bearer JWT (`Authorization: Bearer {{access_token}}`)
- **Notes:** Send manually; review placeholders. Complete authentication first. Administrator role or configured X-Admin-Key is required for admin routes.

**Path params**

| Key | Dart type | Value |
| --- | --- | --- |
| `user_id` | `String` | resource id (UUID / string from list/create response) |

**Query params**

| Key | Required | Dart type | Possible / example |
| --- | --- | --- | --- |
| `role` | yes | `String` | example _required — real value bhejo_ |

_Response:_ JSON object/array — exact shape OpenAPI / live call se verify karo.

---

## Env vars (Postman → Flutter)

| Postman var | Flutter source |
| --- | --- |
| `base_url` | `EngineApi.baseUrl` / `--dart-define=API_BASE_URL` |
| `access_token` | after login/register → `sessionStorage['pivot.access']` |
| `refresh_token` | after login/register → `sessionStorage['pivot.refresh']` |
| `email` / `password` | login form fields |
| `job_id`, `idea_id`, `memory_id`, … | previous response se lo |

_Generated from 242 Postman requests. Re-run: `python scripts/gen_flutter_api_guide.py`_
