"""FastAPI application composition.

This module owns framework construction, middleware, static assets, and router
registration.  Business orchestration belongs to workflow services; endpoint
translation belongs to router modules.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from auth_service import (
    SESSION_COOKIE_SECURE,
    SESSION_MAX_AGE_SECONDS,
    SESSION_SECRET_KEY,
    provision_synthetic_local_user,
)
from config import get_settings
from database import get_engine
from db_ops import upgrade_database
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from request_audit import REQUEST_AUDIT_LOGGER, request_id_for
from routers.api import app as api_router
from routers.auth import router as auth_router
from routers.web import router as ui_router
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import Response


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Initialize durable infrastructure for the application lifetime."""
    upgrade_database(get_engine())
    provision_synthetic_local_user()
    yield


def create_app() -> FastAPI:
    """Compose and return the configured HTTP application."""
    settings = get_settings()
    application = FastAPI(
        title="Pipeline of Pipelines",
        description=(
            "Auditable data-transformation platform for heterogeneous client files."
        ),
        version="0.1.0",
        lifespan=lifespan,
    )

    @application.exception_handler(PermissionError)
    async def permission_denied(request: Request, exc: PermissionError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    application.add_middleware(
        SessionMiddleware,
        secret_key=SESSION_SECRET_KEY,
        session_cookie="session",
        max_age=SESSION_MAX_AGE_SECONDS,
        same_site="lax",
        https_only=SESSION_COOKIE_SECURE,
        path="/",
    )

    @application.middleware("http")
    async def add_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Apply browser protections and emit safe authenticated-request audit logs."""
        request_id = request_id_for(request)
        request.state.request_id = request_id
        started_at = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=()"
        )
        if settings.app_environment == "production":
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains"
            )
        response.headers["X-Request-ID"] = request_id

        actor_user_id = getattr(request.state, "actor_user_id", None)
        if actor_user_id is not None:
            REQUEST_AUDIT_LOGGER.info(
                json.dumps(
                    {
                        "severity": "INFO",
                        "message": "authenticated_request",
                        "request_id": request_id,
                        "actor_user_id": actor_user_id,
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": response.status_code,
                        "duration_ms": round((time.perf_counter() - started_at) * 1000),
                    }
                )
            )
        return response

    application.mount(
        "/static",
        StaticFiles(directory=str(settings.static_dir)),
        name="static",
    )
    application.include_router(ui_router)
    application.include_router(auth_router)
    application.include_router(api_router)
    return application


app = create_app()
