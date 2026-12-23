import logging
from contextlib import asynccontextmanager
from uuid import uuid4

import structlog
from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.exceptions import LockError, RedisError
from sqlalchemy import text
from starlette.exceptions import HTTPException

from app.api.admin import router as admin_router
from app.api.audience import router as audience_router
from app.api.audits import router as audits_router
from app.api.auth import router as auth_router
from app.api.backend_gaps_commercial import router as backend_gaps_commercial_router
from app.api.backend_gaps_core import router as backend_gaps_core_router
from app.api.backend_gaps_planning import router as backend_gaps_planning_router
from app.api.commercial import router as commercial_router
from app.api.completion_audience import router as completion_audience_router
from app.api.completion_brands import router as completion_brands_router
from app.api.completion_engine import router as completion_engine_router
from app.api.completion_leaders import admin_router as completion_leaders_admin_router
from app.api.completion_leaders import router as completion_leaders_router
from app.api.completion_media import router as completion_media_router
from app.api.completion_platforms import router as completion_platforms_router
from app.api.completion_reports import router as completion_reports_router
from app.api.creator import router as creator_router
from app.api.engine import router as engine_router
from app.api.foundations import admin_router as foundation_admin_router
from app.api.foundations import router as foundations_router
from app.api.identity import router as identity_router
from app.api.ingestion import router as ingestion_router
from app.api.instagram import router as instagram_router
from app.api.memory import router as memory_router
from app.api.performance import admin_router as performance_admin_router
from app.api.performance import router as performance_router
from app.api.platform import admin_router as platform_admin_router
from app.api.platform import billing_router, platform_router
from app.api.publishing import router as publishing_router
from app.api.strategy import router as strategy_router
from app.api.understanding import router as understanding_router
from app.api.v4_data import admin_router as v4_data_admin_router
from app.api.v4_data import router as v4_data_router
from app.api.v4_marketplace import router as v4_marketplace_router
from app.api.v4_media import router as v4_media_router
from app.api.v4_workers import admin_router as v4_workers_admin_router
from app.api.v4_workers import router as v4_workers_router
from app.core.body_limits import RequestBodyLimits
from app.core.config import get_settings
from app.core.debug_logging import APIAccessLogging, APIDebugLogging, emit, initial_path, log_path
from app.core.errors import AppError
from app.db.session import Session, engine
from app.models import completion as _completion_models  # noqa: F401
from app.schemas.responses import ErrorResponse, HealthResponse
from app.services import foundation_events as _foundation_events  # noqa: F401

s = get_settings()
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
structlog.configure(
    processors=[structlog.processors.TimeStamper(fmt="iso"), structlog.processors.JSONRenderer()]
)


@asynccontextmanager
async def lifespan(app):
    app.state.redis = await create_pool(RedisSettings.from_dsn(s.redis_url))
    try:
        yield
    finally:
        from app.services.apify import close_shared_apify_client
        from app.services.http_pool import close_http_client

        await close_http_client()
        await close_shared_apify_client()
        try:
            await app.state.redis.aclose()
        finally:
            await engine.dispose()


app = FastAPI(
    title="Instagram Creator Audit API",
    version="1.0.0",
    lifespan=lifespan,
    description="Async creator audits. Authenticate with a Bearer access token; poll queued jobs or use authenticated SSE.",
    responses={
        code: {"model": ErrorResponse}
        for code in (400, 401, 404, 409, 413, 422, 429, 500, 502, 503)
    },
)
_cors_origins = s.cors_origin_list
_cors_allow_all = "*" in _cors_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if _cors_allow_all else _cors_origins,
    # Browsers forbid Allow-Origin * together with credentials.
    allow_credentials=bool(_cors_origins) and not _cors_allow_all,
    allow_methods=["*"] if _cors_allow_all else ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"] if _cors_allow_all else [
        "Authorization",
        "Content-Type",
        "X-Request-ID",
        "Idempotency-Key",
    ],
    expose_headers=["X-Request-ID"],
)
app.add_middleware(RequestBodyLimits)


@app.middleware("http")
async def request_id(request: Request, call_next):
    request.state.request_id = getattr(request.state, "request_id", None) or str(uuid4())
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.url.path.startswith("/api/v1/"):
        response.headers.setdefault("Cache-Control", "private, no-store")
    return response


app.add_middleware(APIDebugLogging)
app.add_middleware(APIAccessLogging)


@app.exception_handler(AppError)
async def app_error(request, exc):
    return JSONResponse(
        {"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        status_code=exc.status,
    )


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    errors = [{"loc": e["loc"], "type": e["type"], "message": e["msg"]} for e in exc.errors()]
    return JSONResponse(
        {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Invalid request",
                "details": {"errors": errors},
            }
        },
        status_code=422,
    )


@app.exception_handler(HTTPException)
async def http_error(request, exc):
    return JSONResponse(
        {"error": {"code": "HTTP_ERROR", "message": str(exc.detail), "details": {}}},
        status_code=exc.status_code,
    )


@app.exception_handler(Exception)
async def unexpected_error(request, exc):
    structlog.get_logger().error("request_failed", error_type=type(exc).__name__)
    if initial_path(request.url.path):
        emit(
            "api_debug_response",
            body={"error": {"code": "INTERNAL_ERROR", "message": "Request failed", "details": {}}},
            request_id=getattr(request.state, "request_id", None),
            method=request.method, path=log_path(request.url.path), status_code=500,
        )
    # ServerErrorMiddleware renders this handler outside the normal CORS layer.
    # Preserve a trusted web client's ability to read the sanitized failure.
    headers = {}
    origin = request.headers.get("origin")
    if origin and s.is_trusted_frontend(origin):
        if "*" in s.cors_origin_list:
            headers = {
                "Access-Control-Allow-Origin": "*",
            }
        else:
            headers = {
                "Access-Control-Allow-Origin": origin.rstrip("/"),
                "Access-Control-Allow-Credentials": "true",
                "Vary": "Origin",
            }
    return JSONResponse(
        {"error": {"code": "INTERNAL_ERROR", "message": "Request failed", "details": {}}},
        status_code=500,
        headers=headers,
    )


@app.exception_handler(RedisError)
async def redis_error(request, exc):
    if isinstance(exc, LockError):
        return await app_error(
            request,
            AppError(
                "RESOURCE_BUSY",
                "Another save is still finishing. Wait a few seconds and try again.",
                409,
            ),
        )
    return await app_error(
        request, AppError("QUEUE_UNAVAILABLE", "Redis is temporarily unavailable", 503)
    )


@app.get("/health", tags=["Ops"], response_model=HealthResponse)
async def health():
    return {"status": "ok"}


@app.get("/ready", tags=["Ops"], response_model=HealthResponse)
async def ready(request: Request):
    try:
        async with Session() as db:
            await db.execute(text("SELECT 1"))
        await request.app.state.redis.ping()
    except Exception:
        raise AppError("NOT_READY", "Database or Redis is unavailable", 503) from None
    return {"status": "ready"}


app.include_router(auth_router, prefix="/api/v1")
app.include_router(instagram_router, prefix="/api/v1")
app.include_router(ingestion_router, prefix="/api/v1")
app.include_router(identity_router, prefix="/api/v1")
app.include_router(understanding_router, prefix="/api/v1")
app.include_router(creator_router, prefix="/api/v1")
app.include_router(audits_router, prefix="/api/v1")
app.include_router(memory_router, prefix="/api/v1")
app.include_router(engine_router, prefix="/api/v1")
app.include_router(foundations_router, prefix="/api/v1")
app.include_router(foundation_admin_router, prefix="/api/v1")
app.include_router(commercial_router, prefix="/api/v1")
app.include_router(admin_router, prefix="/api/v1")
app.include_router(audience_router, prefix="/api/v1")
app.include_router(strategy_router, prefix="/api/v1")
app.include_router(publishing_router, prefix="/api/v1")
app.include_router(performance_router, prefix="/api/v1")
app.include_router(performance_admin_router, prefix="/api/v1")
app.include_router(platform_admin_router, prefix="/api/v1")
app.include_router(billing_router, prefix="/api/v1")
app.include_router(platform_router, prefix="/api/v1")
# 144-feature completion round (v3): additive routers, existing routes untouched.
for _completion_router in (
    completion_engine_router,
    completion_reports_router,
    completion_audience_router,
    completion_media_router,
    completion_leaders_router,
    completion_leaders_admin_router,
    completion_brands_router,
    completion_platforms_router,
):
    app.include_router(_completion_router, prefix="/api/v1")
# v4 completion round: Daily3 wiring, workers, media, marketplace, data.
for _v4_router in (
    v4_workers_router,
    v4_workers_admin_router,
    v4_media_router,
    v4_marketplace_router,
    v4_data_router,
    v4_data_admin_router,
):
    app.include_router(_v4_router, prefix="/api/v1")
# Backend-gaps completion round (2026-12-23): additive routers for the
# 137 page gaps — TikTok/Evidence Loop/named features/video/comments (core),
# Calendar events/dashboard/analytics/creation/stories/content-bank/planner
# (planning), brand gate/leads/invoices/revenue/notifications/legal/public/
# admin/reports/marketplace (commercial). Existing routes untouched.
for _backend_gaps_router in (
    backend_gaps_core_router,
    backend_gaps_planning_router,
    backend_gaps_commercial_router,
):
    app.include_router(_backend_gaps_router, prefix="/api/v1")
