# Stage 2 — Content understanding

Scope: Instagram-first backend; transcript-based video understanding and actual
image/carousel analysis. Video frames, visual scenes/actions, video OCR and originality
verification remain explicitly unsupported. Mixed-carousel video gaps remain visible.

## Feature delivery

| Feature | Delivered behavior |
|---|---|
| F021 | Shared deterministic admission before provider analysis: removed/overflow content stays metadata-only; active admitted content uses the ordinary mid pass. Deep processing is a separate 5–10-example workflow. Source/model/prompt/schema cache keys avoid repeated interpretation. |
| F059 | Local CPU Whisper speech with original-language transcript and observed segments. Permitted native video audio fallback when acquired transcripts are unavailable. Grounded hook/body/CTA/payoff/topic/spoken-action observations; spoken actions never verify visible actions. Static-image OCR and visible CTA use their actual image pipeline. |
| F060 | Exact transcript quotations, validated segment indices, finite ordered intervals and observed-duration bounds. Timestamp fields remain null without actual timings. Multilingual quotations stay unchanged. Silent/unintelligible audio returns an honest supported state without invented visual content. Pacing is explicitly whitespace tokens per observed media duration, not cut timing. |
| F067 | Existing static-image composition, OCR, hierarchy, subjects and purpose reused through the common content-upload workflow. Visible CTA must quote recorded OCR. Each field carries model/route/prompt/schema provenance and available provider receipt IDs. |
| F064 | Existing authorized ordered child acquisition and whole-sequence review retained. Native provider ordering, exact position/key validation and per-child facts prevent cover-only success. Missing/video children remain incomplete. |
| F066 | Normalized image-byte reuse independent of slide position; order-sensitive sequence keys; schema/prompt/provider-route changes invalidate reuse. Identical speech can reuse analysis while creating a separate receipt for every repost/post. Publication outcomes remain separate. No unsupported semantic-originality claim. |
| F068 | Administrator-owned immutable named/revisioned gold imports, source/schema validation, submitted prediction evaluation and same-gold/schema drift comparison. Invalid/missing cases do not count as success. Results are explicitly empirical exact-label checks, not semantic accuracy certification or calibrated confidence. Existing provider repair/fallback, retries and explicit migrations remain integrated. |
| F061 | Deterministic high/low observed-counter examples within each format, uncertainty and diversity selection, 5–10 requested examples and explicit insufficient-sample state. Deeper text reasoning reviews ordinary speech/image facts without overwriting or downgrading the ordinary pass. Partial deep supply reports gaps. |

## End-to-end integration

OAuth acquisition → ordinary admitted post analysis → durable speech-understanding
child job → validated structured observations → owned review API → generation evidence.
New native content does not enter generation through metadata or the Reel fallback
while its required structured review is pending. Static/carousel observations become
eligible after their image analysis completes. These observations are content context,
not qualified proof of performance.

Current-account identity, consent/flags, owned uploads, durable job controls, provider
usage and expiry/deletion handling reuse the shared foundations. A separate failed
understanding job preserves the ordinary analysis and exposes its own failure state.

## APIs and operator workflow

1. `GET /api/v1/analysis/speech-capability`: selected provider/model, installed runtime,
   cached weights, policy version and whether paid speech is active.
2. `GET /api/v1/analysis/admission/{post_id}`: inspect the deterministic cost tier.
3. `POST /api/v1/analysis/content`: choose exactly one owned `post_id` or `upload_id`
   and provide `allow_external_analysis: true`. Returns a durable job ID. Image uploads
   use the shared image pipeline; audio/video uploads use speech; text uploads retain
   explicitly unknown timing.
4. Poll the existing job API, then `GET /api/v1/analysis/content/{review_id}`.
5. Existing `/visual-reviews` and native `/publications/{id}/visual-review` handle
   ordered carousel/image packages. Their response contract now includes the typed
   visual review envelope and full per-asset/sequence provenance.
6. `POST /api/v1/analysis/contrasting` with `count` from 5 to 10 queues a deeper batch.
7. `PUT /api/v1/admin/analysis/speech-policy` accepts `provider: local` or `disabled`,
   a `tiny`/`base`/`small` model and `expected_version`. The returned `expected_version`
   is the next write's version. Read `policy_version` from the capability API before
   updating. Generic admin configuration cannot overwrite this protected policy.
8. `POST /api/v1/admin/analysis/gold-sets` imports authorized labels with name/revision,
   provenance and cases using `speech`, `image` or `sequence` schemas. Changed labels
   require a new revision. No expert-labelled production corpus is fabricated.
9. `POST /api/v1/admin/analysis/evaluations` submits exactly one prediction per gold
   case, model/prompt revision, and optional compatible baseline/drop tolerance.
   `GET` on the same path lists owned gold/evaluation records. Authorization is required.

All initiation examples are in the generated Postman workflow. Mutating analysis and
evaluation requests use the existing Idempotency-Key convention. Admin policy writes
use optimistic version checks.

## Local speech setup and limits

The local environment has `faster-whisper`, `av`, and bundled FFmpeg installed. The
configured `small` multilingual model is downloaded under ignored `.local/models`.
The existing Docker speech extra includes the same runtime; Docker retains its own
model volume. CPU concurrency is bounded by the shared speech lock and configured
thread count. Audio decoding rejects oversize/duration-limit input rather than
returning a silently truncated transcript. Temporary PCM is removed after use.

Paid speech is not enabled for this delivery. It can remain disabled, and the existing
replaceable provider interface can support a later explicitly configured paid adapter.
Disabling speech preserves the creator-supplied UTF-8 transcript alternative.

## Evidence and boundaries

Targeted tests cover source/timestamp rejection, silent/multilingual handling,
admission, repost receipts, deep-selection preservation, gold/drift checks, admin
boundaries, speech disable/text fallback, ordinary-worker → speech-worker → generation
integration and image-upload worker execution. Infrastructure checks use disposable
PostgreSQL schemas and isolated real Redis queues.

Real local speech passed both direct decoding/inference and the owned upload →
transcription job flow using synthetic audio. Configured live LLM speech-fact and
image/OCR calls passed schema validation on synthetic fixtures; both reported zero
cost. This is a functional provider smoke check, not statistical quality certification.
No actual creator content was used for those live model checks.

Persistence uses existing owned EngineEvent/MediaUpload/IngestedPost records, including
versioned analysis receipts, gold sets and evaluations; no additional migration was
needed beyond head 0006. Other platforms, full video visuals, production labelled
quality acceptance, and Flutter-to-API integration are outside this implementation scope.

## Final checkpoint

- 83 affected offline checks passed; 44 PostgreSQL/Redis checks passed.
- Real owned-upload local-speech job test and live HTTP/ARQ/Whisper smoke passed.
- Live configured speech-fact/image schema smoke passed; both reported zero cost.
- Ruff clean; mypy passes 120 app files; API/Postman 228/228; remaining broader response gaps 77.
- API readiness 200; regular worker health check passed. Both processes remain running.
- All 28 Stage 0â€“2 backend contracts are marked implemented within the scope above.
