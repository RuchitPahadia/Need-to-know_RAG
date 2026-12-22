"""The local demo behind `nkrag demo` (docs/plans/demo-ui.md and companies.md). `create_app()` never mounts anything
from here.

The outer app has the static page and the company routes. Every company is the real app under `/c/<slug>/`, over its
own database and OpenFGA store, so the demo cannot show or change anything the application itself has stored.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import SecretStr
from pydantic_settings import BaseSettings
from starlette.middleware.trustedhost import TrustedHostMiddleware

from api import companies
from api.guard import GuardMiddleware
from core.companies import SAMPLE_ROOT
from core.company_stack import CompanyBackend
from core.config import ENV_FILES, Settings, check_llm_endpoint
from core.llm import LLM
from core.logging import configure_logging

UI_DIR = Path(__file__).resolve().parent / "ui"
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
}


class DemoRefused(RuntimeError):
    """The demo will not run like this. The message is one line, safe to print."""


# ---------------------------------------------------------------- settings
class _AppEnvProbe(BaseSettings):
    """APP_ENV as configured. Read on its own: `Settings` cannot be built first, because its default is prod and prod
    rejects a signing key."""

    model_config = Settings.model_config
    app_env: str = ""


def demo_settings(*, env_file: Any = ENV_FILES) -> Settings:
    probe = _AppEnvProbe(_env_file=env_file)
    if "app_env" in probe.model_fields_set and probe.app_env.strip().lower() == "prod":
        raise DemoRefused("APP_ENV=prod is set: `nkrag demo` never runs in production.")
    forced: dict[str, Any] = {
        "app_env": "dev",
        "ingest_mode": "inline",
        "local_source_root": str(SAMPLE_ROOT),
        # The configured ids are the application's: every company gets the ids of its own store.
        "openfga_store_id": None,
        "openfga_authorization_model_id": None,
    }
    settings = Settings(_env_file=env_file, **forced)
    if settings.llm_provider == "openai_compat" and settings.llm_allow_remote:
        # The page says an openai_compat model writes "on this computer", so that has to be true.
        try:
            check_llm_endpoint(settings.llm_base_url, model=settings.llm_model)
        except ValueError:
            raise DemoRefused(
                "`nkrag demo` needs an openai_compat model on this computer: set LLM_BASE_URL to loopback."
            ) from None
    if settings.auth_dev_signing_key is None:
        settings = settings.model_copy(update={"auth_dev_signing_key": SecretStr(secrets.token_urlsafe(48))})
    return settings


# ---------------------------------------------------------------- page
router = APIRouter()


def _asset(name: str, media_type: str) -> Response:
    # Explicit media types, one route per file: StaticFiles takes types from the Windows registry.
    return Response((UI_DIR / name).read_bytes(), media_type=media_type, headers=PAGE_HEADERS)


@router.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/demo")


@router.get("/demo", include_in_schema=False)
async def page() -> Response:
    return _asset("index.html", "text/html")


@router.get("/demo/style.css", include_in_schema=False)
async def style() -> Response:
    return _asset("style.css", "text/css")


@router.get("/demo/app.js", include_in_schema=False)
async def script() -> Response:
    return _asset("app.js", "text/javascript")


# ---------------------------------------------------------------- app
def create_demo_app(settings: Settings, backend: CompanyBackend, llm: LLM) -> FastAPI:
    """`settings` come from `demo_settings()`; `llm` is the one the companies share. `app.state.host.start()` opens
    the sample; leaving the lifespan closes whatever is open."""
    if settings.app_env != "dev" or Path(settings.local_source_root).resolve() != SAMPLE_ROOT.resolve():
        raise DemoRefused("The demo needs APP_ENV=dev and the bundled sample data as its source.")
    configure_logging(settings.log_level)
    host = companies.CompanyHost(settings, backend, llm)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await host.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.host = host
    app.include_router(router)
    app.include_router(companies.router)
    app.mount("/c", companies.CompanyDispatch(host))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "The request is not valid."}, status_code=422)  # never echo the input

    # The last one added is the outermost: a rejected Host still gets the guard's response headers.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS, www_redirect=False)
    app.add_middleware(GuardMiddleware, max_body_bytes=settings.max_request_body_bytes)
    return app
