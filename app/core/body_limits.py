"""Bound streaming bodies and authenticate multipart uploads before parsing them."""

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import decode


class RequestBodyLimits:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        multipart = (
            headers.get(b"content-type", b"").lower().startswith(b"multipart/form-data")
            and scope.get("path", "").rstrip("/") == "/api/v1/uploads"
        )
        if multipart:
            authorization = headers.get(b"authorization", b"").decode("latin1")
            try:
                scheme, _, value = authorization.partition(" ")
                if scheme.casefold() != "bearer" or not value:
                    raise AppError(
                        "INVALID_TOKEN", "A valid access token is required before upload", 401
                    )
                decode(value, "access")
            except AppError as exc:
                response = JSONResponse(
                    {"error": {"code": exc.code, "message": exc.message, "details": {}}},
                    status_code=401,
                )
                return await response(scope, receive, send)
        settings = get_settings()
        limit = (
            (settings.engine_max_upload_mb + 1) * 1024 * 1024
            if multipart
            else settings.max_json_body_bytes
        )
        content_lengths = [
            value for key, value in scope.get("headers", []) if key.lower() == b"content-length"
        ]
        try:
            length = int(content_lengths[0]) if content_lengths else 0
            if len(content_lengths) > 1 or length < 0:
                raise ValueError()
        except ValueError:
            return await JSONResponse(
                {
                    "error": {
                        "code": "INVALID_CONTENT_LENGTH",
                        "message": "Invalid request length",
                        "details": {},
                    }
                },
                status_code=400,
            )(scope, receive, send)
        if length > limit:
            return await JSONResponse(
                {
                    "error": {
                        "code": "REQUEST_TOO_LARGE",
                        "message": "Request body exceeds the configured limit",
                        "details": {"max_bytes": limit},
                    }
                },
                status_code=413,
            )(scope, receive, send)
        consumed = 0

        async def bounded_receive():
            nonlocal consumed
            message = await receive()
            if message["type"] == "http.request":
                consumed += len(message.get("body", b""))
                if consumed > limit:
                    raise HTTPException(413, "Request body exceeds the configured limit")
            return message

        return await self.app(scope, bounded_receive, send)
