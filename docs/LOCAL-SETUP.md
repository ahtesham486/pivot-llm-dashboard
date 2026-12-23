# Local setup — Roman Urdu guide

## Abhi kya ready hai

- Docker ki stale socket startup error repair ki gayi; purane runtime folders backup names ke saath retained hain. Docker volumes ya database delete nahi kiye.
- API, ARQ worker, PostgreSQL/pgvector aur Redis Docker mein running hain.
- `.env` mein supplied Meta app ID/secret, Apify aur OpenRouter credentials configured hain. Keys Git mein nahi hain.
- Apify aur OpenRouter read-only credential verification ne HTTP 200 return kiya. Meta secret ka real verification Instagram connect ke waqt hoga.
- `FRONTEND_URL` khaali hai. Abhi frontend ki zaroorat nahi; browser mein `http://localhost:8000/docs` use karo.
- Main API sirf localhost port 8000 par bind hai. Public HTTPS tunnel sirf `/api/v1/instagram/callback` allow karta hai. Auth, audit, memory aur Swagger public nahi hain.

## Meta mein ek setting save karni hai

Current callback URL `.local/callback-url.txt` mein hai (clipboard mein bhi copy ho sakta hai). App dashboard kholo:

https://developers.facebook.com/apps/2578487039315046/use_cases/customize/API-Setup/?use_case_enum=INSTAGRAM_BUSINESS&selected_tab=API-Setup&product_route=instagram-business

1. Step 4 **Set up Instagram business login** → **Business login settings** kholo.
2. **OAuth redirect URIs** mein purana `*.lhr.life` URL hatao (x dabao).
3. Exact naya URI paste karo (abhi):

```text
(see `.local/callback-url.txt` — free tunnel host changes; paste the current value)
```

4. **Deauthorize callback URL** aur **Data deletion request URL** abhi khaali chhoro — local tunnel sirf OAuth callback expose karta hai. Yeh production domain ke baad fill karna.
5. **Save** dabao. Green tick Step 4 par rehna chahiye.

**Configure webhooks / Callback URL mein mat paste karna**; v1 mein webhooks nahi hain.

App development mode mein accepted Instagram Tester role aur Business/Creator Instagram account chahiye. Meta dashboard ka app ID aur Instagram app ID alag ho sakte hain; backend mein supplied Instagram app ID `2207167003507449` configured hai.

## API ko use kaise karna hai

1. `http://localhost:8000/docs` kholo.
2. `POST /api/v1/auth/connect` → Try it out. Sirf Instagram username do, e.g. `{"username":"earnovalab"}`. **Password nahi.**
3. Response ka `authorization_url` browser mein kholo → Instagram/Meta consent complete karo (Tester + Business/Creator account).
4. Success page par `session_id` dikhega. Docs mein `GET /api/v1/auth/session/{session_id}` chalao → `access_token` copy karo.
5. Swagger **Authorize** → token paste (Bearer prefix ki zaroorat nahi).
6. `GET /api/v1/instagram/account` se connected status check karo.
7. `POST /api/v1/influencers` mein 1–3 public creator handles add karo. Job IDs ko `GET /api/v1/analysis/{job_id}` se poll karo.
8. `PUT /api/v1/questionnaire` fill karo; example `docs/API.md` mein hai.
9. `POST /api/v1/audits` with `{}`. Phir `/audits/{id}` aur `/audits/{id}/result` se progress/result lo.

## Kal dobara kaise chalana hai

Docker Desktop kholo. Project folder ke PowerShell mein:

```powershell
.\scripts\start-local.ps1
```

Yeh containers, callback gateway aur SSH tunnel start/reuse karega, issued callback URL `.env` mein update karega aur API/worker environment reload karega. Agar PowerShell scripts disabled hon to commands ko apni approved execution policy ke mutabiq run karo.

Free tunnel ka hostname session restart hone par badal sakta hai. Naya URL aaye to Meta OAuth redirect field bhi update karna hoga. Computer aur tunnel running rehne chahiye. Permanent deployment ke liye stable domain/server chahiye.

Public ingress abhi sirf OAuth ke liye hai. Meta deauthorization/data-deletion callbacks ko publicly host karna production setup ka separate step hai; unhein is restricted tunnel par register mat karo.
