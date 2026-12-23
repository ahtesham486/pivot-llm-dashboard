"""Development-only public ingress: exposes exactly the Instagram OAuth callback.

Run on 127.0.0.1:8001 and point a development tunnel at that port. The main API,
Swagger, auth, account and audit endpoints remain on local port 8000.
"""

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/api/v1/instagram/callback")
async def instagram_callback(request: Request):
    async with httpx.AsyncClient(timeout=70, follow_redirects=False, trust_env=False) as client:
        try:
            upstream = await client.get(
                "http://127.0.0.1:8000/api/v1/instagram/callback",
                params={
                    key: request.query_params[key]
                    for key in ("code", "state", "error")
                    if key in request.query_params
                },
            )
        except httpx.HTTPError:
            return Response(
                "Local backend unavailable. Start the backend and try connecting again.",
                status_code=503,
            )
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    if "location" in upstream.headers:
        headers["Location"] = upstream.headers["location"]
    return Response(
        upstream.content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "text/html"),
        headers=headers,
    )
