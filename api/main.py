"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from api.routes import admin, dev, router
from core.authz import AuthzUnavailable
from core.config import Settings, get_settings
from core.logging import configure_logging, get_logger
from core.services import Services, open_services

log = get_logger(__name__)


def create_app(services: Services | None = None, settings: Settings | None = None) -> FastAPI:
    """Pass `services` to inject fakes (tests); otherwise real backends open in the lifespan."""
    settings = settings or (services.settings if services else get_settings())
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if services is not None:
            app.state.services = services
            yield
            return
        async with open_services(settings) as real:
            app.state.services = real
            if settings.ingest_mode == "queue":
                from worker.queue import ArqDispatcher

                app.state.dispatcher = await ArqDispatcher.connect(settings)
            yield

    app = FastAPI(title="Need-to-Know RAG", version="0.1.0", lifespan=lifespan)
    if services is not None:
        app.state.services = services  # usable without running the lifespan (ASGI test transport)
    app.include_router(router)
    app.include_router(admin)
    if settings.app_env == "dev":
        app.include_router(dev)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > settings.max_request_body_bytes:
            return JSONResponse({"detail": "Request too large"}, status_code=413)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"  # THREAT_MODEL T8
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(AuthzUnavailable)
    async def authz_down(_: Request, exc: AuthzUnavailable) -> JSONResponse:
        log.error("authz_unavailable", error=type(exc).__name__)
        return JSONResponse({"detail": "Service temporarily unavailable"}, status_code=503)  # fail closed

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled_error", error=type(exc).__name__)  # type only: messages may carry content
        status_code = 503 if _is_db_error(exc) else 500
        return JSONResponse({"detail": "Internal error"}, status_code=status_code)

    return app


def _is_db_error(exc: Any) -> bool:
    try:
        import psycopg

        return isinstance(exc, psycopg.Error)
    except ImportError:  # pragma: no cover
        return False


def app_factory() -> FastAPI:
    """Entry point for `uvicorn --factory api.main:app_factory`."""
    return create_app()
