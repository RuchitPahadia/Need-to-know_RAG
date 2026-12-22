"""The local demo page behind `nkrag demo` (docs/plans/demo-ui.md). `create_app()` never mounts anything from here.

The app is the real one plus a static page, a presenter's board of who can open what, and a reset. It runs only on the
bundled sample company, because the board shows every title and the reset clears revocations.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import yaml
from fastapi import APIRouter, FastAPI, HTTPException, status
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, SecretStr
from pydantic_settings import BaseSettings
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from api.deps import ServicesDep, UserDep
from api.main import create_app
from api.routes import FORBIDDEN
from core.acl import ADMIN_OBJECT
from core.config import ENV_FILES, PROJECT_ROOT, Settings, check_llm_endpoint
from core.logging import get_logger
from core.revocation import NotAdmin
from core.services import Services
from core.sources.base import AclValidationError, SourceUnavailable
from core.sources.local import LocalFolderSource
from core.store import LockBusy
from core.types import DocumentRecord, RelTuple, document_object, user_subject

log = get_logger(__name__)

SAMPLE_ROOT = PROJECT_ROOT / "sample_data"
UI_DIR = Path(__file__).resolve().parent / "ui"
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
}

Via = Literal["everyone", "direct", "group", "folder"]


class DemoRefused(RuntimeError):
    """The demo will not run like this. The message is one line, safe to print."""


class Person(BaseModel):
    id: str
    admin: bool
    groups: list[str]


class BoardDocument(BaseModel):
    id: UUID
    title: str
    path: str


class Access(BaseModel):
    user_id: str
    document_id: UUID
    via: list[Via]


class Board(BaseModel):
    provider: str
    model: str | None
    revoked: int
    people: list[Person]
    documents: list[BoardDocument]
    access: list[Access]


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
    forced: dict[str, Any] = {"app_env": "dev", "ingest_mode": "inline", "local_source_root": str(SAMPLE_ROOT)}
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


async def check_sample_only(services: Services) -> None:
    """Refuse a store holding an active document that is not in the sample manifest."""
    snapshot = await asyncio.to_thread(LocalFolderSource(SAMPLE_ROOT).snapshot)
    local = await services.store.list_documents("local")
    foreign = sum(d.status == "active" and d.source_doc_id not in snapshot.entries for d in local)
    # The store lists by source, so documents of other sources are found through their grants.
    known = {document_object(d.id) for d in local}
    for obj in {t.object for t in await services.authz.read_tuples("document:")} - known:
        try:
            doc = await services.store.get_document_by_id(UUID(obj.partition(":")[2]))
        except ValueError:
            continue
        foreign += doc is not None and doc.status == "active"
    if foreign:
        raise DemoRefused(
            f"The store holds {foreign} active document(s) that are not in the sample data, so the demo will not run. "
            "Point DATABASE_URL at a store that holds only the sample company."
        )


# ---------------------------------------------------------------- board
def _manifest_users() -> list[str]:
    raw = yaml.safe_load((SAMPLE_ROOT / "acl.yaml").read_text(encoding="utf-8"))
    return [str(u) for u in raw.get("users", [])]


def _via(user: str, tuples: set[RelTuple], folders: dict[str, bool], member_of: dict[str, bool]) -> list[Via]:
    """Every path that holds now. It only explains: the batch check on the document decides access."""
    grants = [t.user for t in tuples if t.relation == "viewer"]
    paths: list[Via] = []
    if "user:*" in grants:
        paths.append("everyone")
    if any(t.user == user_subject(user) and t.relation in ("viewer", "owner") for t in tuples):
        paths.append("direct")
    if any(g.endswith("#member") and member_of.get(g.removesuffix("#member"), False) for g in grants):
        paths.append("group")
    if any(t.relation == "parent" and folders.get(t.user, False) for t in tuples):
        paths.append("folder")
    return paths


async def build_board(services: Services) -> Board:
    system, group_tuples, doc_tuples, records, overrides = await asyncio.gather(
        services.authz.read_tuples("system:"),
        services.authz.read_tuples("group:"),
        services.authz.read_tuples("document:"),
        services.store.list_documents("local"),
        services.store.list_overrides(),
    )
    active = {t.user for t in system if t.object == ADMIN_OBJECT and t.relation == "active"}
    admins = {t.user for t in system if t.object == ADMIN_OBJECT and t.relation == "admin"} & active
    manifest = {user_subject(u): i for i, u in enumerate(_manifest_users())}
    subjects = sorted(active, key=lambda s: (s in admins, manifest.get(s, len(manifest)), s))
    ids = [s.partition(":")[2] for s in subjects]

    docs: list[DocumentRecord] = [d for d in records if d.status == "active"]
    objects = [document_object(d.id) for d in docs]
    by_object: dict[str, set[RelTuple]] = {o: set() for o in objects}
    for t in doc_tuples:
        if t.object in by_object:
            by_object[t.object].add(t)
    tuples = [t for ts in by_object.values() for t in ts]
    folders = sorted({t.user for t in tuples if t.relation == "parent"})
    granted_groups = sorted({t.user.removesuffix("#member") for t in tuples if t.user.endswith("#member")})

    async def person(user: str) -> tuple[dict[str, bool], dict[str, bool]]:
        viewable, member_of = await asyncio.gather(
            services.authz.batch_check(user, "viewer", [*objects, *folders]),
            services.authz.batch_check(user, "member", granted_groups),
        )
        return viewable, member_of

    checks = await asyncio.gather(*(person(u) for u in ids))

    access: dict[str, list[Access]] = {o: [] for o in objects}
    for user, (viewable, member_of) in zip(ids, checks, strict=True):
        for doc, obj in zip(docs, objects, strict=True):
            if viewable.get(obj, False):
                access[obj].append(
                    Access(user_id=user, document_id=doc.id, via=_via(user, by_object[obj], viewable, member_of))
                )
    docs = sorted(docs, key=lambda d: (-len(access[document_object(d.id)]), d.title, d.source_doc_id))

    llm = services.llm
    provider = str(getattr(llm, "name", "unknown"))
    model = getattr(llm, "model", None)
    return Board(
        provider=provider,
        model=model if provider != "stub" and isinstance(model, str) else None,
        revoked=len(overrides),
        people=[
            Person(
                id=user,
                admin=subject in admins,
                groups=sorted(
                    t.object.partition(":")[2] for t in group_tuples if t.user == subject and t.relation == "member"
                ),
            )
            for user, subject in zip(ids, subjects, strict=True)
        ],
        documents=[BoardDocument(id=d.id, title=d.title, path=d.source_doc_id) for d in docs],
        access=[a for d in docs for a in access[document_object(d.id)]],
    )


# ---------------------------------------------------------------- routes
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


async def _require_admin(services: Services, user: str, action: str) -> None:
    try:
        await services.revocation.require_admin(user, action)
    except NotAdmin:
        raise FORBIDDEN from None


@router.get("/demo/board", response_model=Board)
async def board(user: UserDep, services: ServicesDep) -> Board:
    await _require_admin(services, user, "demo_board")
    return await build_board(services)


@router.post("/demo/reset", response_model=Board)
async def reset(user: UserDep, services: ServicesDep) -> Board:
    """Clear the revocations, then run the normal sync: the grants come back from the source, never from here."""
    await _require_admin(services, user, "demo_reset")
    source = LocalFolderSource(SAMPLE_ROOT, max_document_bytes=services.settings.max_document_bytes)
    await services.revocation.audit(user, "demo_reset", f"source:{source.name}")
    try:
        # Nothing is cleared unless a sync can follow: no other sync running and a readable source.
        async with services.store.lock(f"sync:{source.name}", wait=False):
            await asyncio.to_thread(source.snapshot)
            await services.store.remove_overrides(sorted(await services.store.list_overrides()))
    except LockBusy:
        raise HTTPException(status.HTTP_409_CONFLICT, "A sync of this source is already running") from None
    except (AclValidationError, SourceUnavailable):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "The source is invalid; nothing was changed"
        ) from None
    try:
        failed = len((await services.ingest.sync(source)).failed)
    except (LockBusy, AclValidationError, SourceUnavailable):
        failed = -1  # the revocations are cleared but the grants are not back: not a clean 409 or 422 any more
    if failed:
        # A board here would read as success while keys are still missing.
        log.warning("demo_reset_incomplete", failed=failed)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "The reset is incomplete; run it again")
    return await build_board(services)


# ---------------------------------------------------------------- app
def create_demo_app(settings: Settings, services: Services | None = None) -> FastAPI:
    """`settings` come from `demo_settings()`. Without `services`, real backends open in the lifespan."""
    if settings.app_env != "dev" or Path(settings.local_source_root).resolve() != SAMPLE_ROOT.resolve():
        raise DemoRefused("The demo needs APP_ENV=dev and the bundled sample data as its source.")
    app = create_app(services=services, settings=settings)
    app.include_router(router)
    # Appended, so it is the innermost middleware: a rejected Host still gets the guard's response headers.
    app.user_middleware.append(Middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS, www_redirect=False))

    opened = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with opened(app):
            await check_sample_only(app.state.services)
            yield

    app.router.lifespan_context = lifespan
    return app
