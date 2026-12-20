"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from api.guard import GuardMiddleware, _is_db_error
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
    if settings.app_env == "dev" and settings.auth_dev_signing_key is None:
        raise RuntimeError("APP_ENV=dev requires AUTH_DEV_SIGNING_KEY (see .env.example)")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if services is not None:
            app.state.services = services
            yield
            return
        async with open_services(settings) as real:
            app.state.services = real
            dispatcher = None
            if settings.ingest_mode == "queue":
                from worker.queue import ArqDispatcher

                dispatcher = await ArqDispatcher.connect(settings)
                app.state.dispatcher = dispatcher
            try:
                yield
            finally:
                if dispatcher is not None:
                    await dispatcher.close()

    app = FastAPI(title="Need-to-Know RAG", version="0.2.0", lifespan=lifespan)
    if services is not None:
        app.state.services = services  # usable without running the lifespan (ASGI test transport)
    app.include_router(router)
    app.include_router(admin)
    if settings.app_env == "dev":
        app.include_router(dev)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Never echo the rejected input back (it can be a question, i.e. user content). Audit api-auth#9.
        errors = [
            {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")} for e in exc.errors()
        ]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(AuthzUnavailable)
    async def authz_down(_: Request, exc: AuthzUnavailable) -> JSONResponse:
        log.error("authz_unavailable", error=type(exc).__name__)
        return JSONResponse({"detail": "Service temporarily unavailable"}, status_code=503)  # fail closed

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled_error", error=type(exc).__name__)  # type only: messages may carry content
        return JSONResponse({"detail": "Internal error"}, status_code=503 if _is_db_error(exc) else 500)

    app.add_middleware(GuardMiddleware, max_body_bytes=settings.max_request_body_bytes)
    return app


def app_factory() -> FastAPI:
    """Entry point for `uvicorn --factory api.main:app_factory`."""
    return create_app()
