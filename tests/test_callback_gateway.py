import httpx
import respx

from app.callback_gateway import app


@respx.mock
async def test_gateway_only_exposes_callback():
    route = respx.get("http://127.0.0.1:8000/api/v1/instagram/callback").mock(
        return_value=httpx.Response(200, text="Connected")
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as client:
        for path in ("/docs", "/openapi.json", "/api/v1/me", "/api/v1/audits", "/health"):
            assert (await client.get(path)).status_code == 404
        response = await client.get(
            "/api/v1/instagram/callback?code=test&state=nonce&extra=blocked"
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
    assert dict(route.calls[0].request.url.params) == {"code": "test", "state": "nonce"}
