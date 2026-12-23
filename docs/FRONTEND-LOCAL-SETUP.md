# Frontend local setup

The independent Flutter checkout lives in `frontend/` (remote: https://github.com/SaadSiraj/pivot_web.git).
It is excluded from the backend Git inventory and Docker build context. Keep frontend commits in its own repository; no commit or deployment was made by this task.

The active entry point now uses the custom JWT API and PostgreSQL/Redis engine. Firebase initialization and Firebase auth/onboarding are absent from the active path. The original four-step onboarding and dashboard sidebar are active. Stage 0–3 tools are embedded in the existing navigation; later-stage preview pages retain their design and are explicitly labelled. See [the full walkthrough](WEB-STAGE-0-3-WALKTHROUGH.md).

Flutter 3.47.9 / Dart 3.13.7 are installed under `C:\Users\Builtin Soft\development\flutter`.

From the backend root:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-local-web.ps1
```

The launcher starts the installed Docker Desktop and PostgreSQL/Redis when needed, then applies existing migrations without resetting volumes.

Open http://127.0.0.1:3000 and use http://127.0.0.1:8000/docs for the API.
`-SkipBuild` reuses the current Flutter build. `-NoTunnel` runs local testing without starting a new OAuth tunnel. The frontend API origin can be changed at build time with `--dart-define=API_BASE_URL=...`; never place provider keys or Meta secrets in Dart defines.

For source iteration, from `frontend/`:

```powershell
flutter run -d web-server --web-hostname 127.0.0.1 --web-port 3000 --dart-define=API_BASE_URL=http://127.0.0.1:8000
```

Stop the task-owned static frontend server before using that same port for `flutter run`. The normal launcher uses a production Flutter build and a local-only Python SPA server, including OAuth return routes. Rebuild after changing Dart source.

Full workflow, all 37 feature mappings, administrator setup, validation limits and the required Meta allowlist action: [Frontend Stages 0–3](FRONTEND-STAGE-0-3.md).

The exact current public OAuth redirect is in `.local/callback-url.txt`. Local CORS and return origin are configured; Meta's remote allowlist requires the app owner's login and is not automatically verified. A changed temporary tunnel requires updating that allowlist.
