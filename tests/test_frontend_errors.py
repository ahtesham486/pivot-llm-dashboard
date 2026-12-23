import pytest
from starlette.requests import Request

from app import main


@pytest.mark.parametrize(
    ("cors_origins", "origin", "expected_acao"),
    [
        ("*", "http://localhost:5000", "*"),
        ("*", "https://random.example", "*"),
        ("http://localhost:5000", "http://localhost:5000", "http://localhost:5000"),
        ("http://localhost:5000", "https://untrusted.example", None),
    ],
)
async def test_unexpected_failure_cors_reflects_policy(
    monkeypatch, cors_origins, origin, expected_acao
):
    monkeypatch.setattr(
        main,
        "s",
        main.s.model_copy(
            update={
                "frontend_url": "http://localhost:5000,https://pivot-9f562.web.app",
                "cors_origins": cors_origins,
            }
        ),
    )
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/test",
            "headers": [(b"origin", origin.encode())],
        }
    )
    response = await main.unexpected_error(request, RuntimeError("private exception detail"))
    assert response.status_code == 500
    assert b"private exception detail" not in response.body
    assert response.headers.get("access-control-allow-origin") == expected_acao
