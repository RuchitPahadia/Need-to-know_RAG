"""The companies behind `nkrag demo` (docs/plans/companies.md section 4).

Each open company is its own `create_app()` over its own database and OpenFGA store, served under `/c/<slug>/`, so no
request can name data of another one. `CompanyHost` checks, loads and deletes companies.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from api.deps import ServicesDep, UserDep
from api.main import _log_llm_startup, create_app
from api.routes import FORBIDDEN
from core.access_view import Access, BoardDocument, Person, build_access_view
from core.companies import (
    Check,
    Checked,
    CheckedSource,
    CheckResult,
    Company,
    FolderChanged,
    LoadOutcome,
    Question,
    Unread,
    check,
    companies_dir,
    find_company,
    list_companies,
    load_outcome,
    manifest_users,
    sample_company,
    valid_slug,
)
from core.company_stack import CompanyBackend, OpenCompany
from core.config import Settings
from core.ingest import SyncReport
from core.llm import LLM
from core.logging import get_logger
from core.revocation import NotAdmin
from core.services import Services
from core.sources.base import AclValidationError, SourceUnavailable
from core.store import LockBusy

log = get_logger(__name__)

# Every `detail` and `error` below can be shown on the page, so none of them holds anything from an exception.
NOT_OPEN = "That company is not open."
UNKNOWN = "There is no company folder with that name."
BUSY = "That company is busy; try again when it has finished."
UNLISTED = "The companies folder could not be read; try again."
CHANGED = "The folder changed since it was checked; check it again."
UNAVAILABLE = "The database or the permission service cannot be reached; try again."
DELETE_FAILED = "The stored data could not be deleted; delete it again."
CHANGED_WHILE_LOADING = "The folder changed while it was loading; check it again."
STILL_LOADING = "A document is still marked as loading after an interrupted run; try again in a minute."
HIDDEN = "Until a load succeeds, documents that were edited stay hidden from everyone."
LOAD_FAILED = "The company could not be loaded; check that Postgres and OpenFGA are running and try again."


class LoadFailed(RuntimeError):
    """A check or a load that did not succeed. The message is one sentence, safe to show."""


class Progress(BaseModel):
    done: int
    total: int


class Item(BaseModel):
    slug: str
    name: str
    state: Literal["closed", "loading", "open"]
    folder: bool
    stored: bool
    admin: str | None
    progress: Progress | None
    error: str | None
    unread: list[Unread]
    questions: list[Question]


class Listing(BaseModel):
    provider: str
    model: str | None
    companies: list[Item]


class LoadRequest(BaseModel):
    fingerprint: str = Field(max_length=128)


class Board(BaseModel):
    provider: str
    model: str | None
    revoked: int
    people: list[Person]
    documents: list[BoardDocument]
    access: list[Access]


def _provider(llm: LLM) -> tuple[str, str | None]:
    provider = str(getattr(llm, "name", "unknown"))
    model = getattr(llm, "model", None)
    return provider, model if provider != "stub" and isinstance(model, str) else None


async def build_board(services: Services, users: list[str]) -> Board:
    """`users` is the manifest order of what was loaded, so a later edit of the folder does not move people about."""
    records, overrides = await asyncio.gather(services.store.list_documents("local"), services.store.list_overrides())
    view = await build_access_view(services.authz, records, users)
    provider, model = _provider(services.llm)
    return Board(
        provider=provider,
        model=model,
        revoked=len(overrides),
        people=view.people,
        documents=view.documents,
        access=view.access,
    )


async def _first_admin(services: Services, users: list[str]) -> str | None:
    view = await build_access_view(services.authz, [], users)
    return next((p.id for p in view.people if p.admin), None)


def _why_not_loaded(report: SyncReport, outcome: LoadOutcome) -> str:
    if report.in_flight:
        return STILL_LOADING
    if any(error.startswith(f"{FolderChanged.__name__}:") for error in report.failed.values()):
        return CHANGED_WHILE_LOADING
    return f"{len(outcome.failed)} of the documents could not be loaded; try again."


def _sentence(exc: Exception) -> str:
    if isinstance(exc, LoadFailed):
        return str(exc)
    if isinstance(exc, LockBusy):
        return "A sync of this company is already running; try again when it has finished."
    if isinstance(exc, FolderChanged):
        return CHANGED_WHILE_LOADING
    if isinstance(exc, (AclValidationError, SourceUnavailable)):
        return "The folder could not be read; check it again."
    return LOAD_FAILED


async def _purge(services: Services, paths: frozenset[str]) -> None:
    """A document that can no longer be parsed must not stay served as what it said before."""
    for path in sorted(paths):
        await services.ingest.delete_document("local", path)


async def _hide_changed(services: Services, checked: Checked) -> bool:
    """Drop every stored document that is not what was checked. The sync gives a new group member their grants before
    it reads any file, and may not finish, so old text or an old title must be gone first. True when there was one."""
    hidden = False
    for record in await services.store.list_documents("local"):
        path = record.source_doc_id
        wanted = (checked.hashes.get(path), checked.titles.get(path))
        if record.status == "active" and (record.content_sha256, record.title) != wanted:
            await services.ingest.delete_document("local", path)
            hidden = True
    return hidden


async def _close(opened: OpenCompany) -> None:
    try:
        await opened.close()
    except Exception as exc:  # whatever is being reported matters more
        log.warning("company_close_failed", error=type(exc).__name__)


@dataclass
class _Served:
    company: OpenCompany
    app: FastAPI
    root: Path  # the folder its stored text came from


@dataclass
class _Entry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # load, reset and delete never overlap
    served: _Served | None = None  # set while `/c/<slug>/` answers, also during a reload
    source: CheckedSource | None = None  # set while loading
    task: asyncio.Task[None] | None = None
    fingerprint: str | None = None  # what was last loaded in full; None after a reload that failed
    users: list[str] = field(default_factory=list)  # manifest order as last loaded
    admin: str | None = None
    unread: list[Unread] = field(default_factory=list)
    error: str | None = None
    hidden: bool = False  # a reload dropped documents that were edited, and none has finished since


class CompanyHost:
    def __init__(self, settings: Settings, backend: CompanyBackend, llm: LLM) -> None:
        self.settings = settings
        self.backend = backend
        self.llm = llm  # shared by all companies; the caller closes it
        self._entries: dict[str, _Entry] = {}

    def served_app(self, slug: str) -> FastAPI | None:
        entry = self._entries.get(slug)
        return entry.served.app if entry and entry.served else None

    async def _companies(self) -> list[Company]:
        try:
            return await asyncio.to_thread(list_companies, companies_dir(self.settings))
        except OSError as exc:
            log.warning("company_list_folders_failed", error=type(exc).__name__)
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, UNLISTED) from None

    async def _stored(self) -> set[str]:
        try:
            return await self.backend.stored_slugs()
        except Exception as exc:
            log.warning("company_list_stored_failed", error=type(exc).__name__)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE) from None

    async def _check_folder(self, company: Company) -> CheckResult:
        return await check(company, max_document_bytes=self.settings.max_document_bytes)

    def _item(self, slug: str, company: Company | None, entry: _Entry | None, stored: bool) -> Item:
        progress = None
        if entry and entry.source:
            done, total = entry.source.progress
            progress = Progress(done=done, total=total)
        served = entry is not None and entry.served is not None
        return Item(
            slug=slug,
            name=company.name if company else slug,
            state="loading" if progress else "open" if served else "closed",
            folder=company is not None,
            stored=stored,
            admin=entry.admin if entry and served else None,
            progress=progress,
            # A folder that cannot be opened has no other place to say why.
            error=(entry.error if entry else None) or (company.problem if company else None),
            unread=entry.unread if entry else [],
            questions=list(company.questions) if company else [],
        )

    async def listing(self) -> Listing:
        # The folders last: a load during a slow database call must not be judged by an older list.
        stored = await self._stored()
        companies = await self._companies()
        for slug, known in list(self._entries.items()):
            if not known.lock.locked():
                await self._retire_if_replaced(known, find_company(companies, slug))
        items: list[Item] = []
        seen: set[str] = set()
        for company in companies:
            # A second folder of the same slug must not show the first one's state.
            owner = bool(company.slug) and company.slug not in seen
            seen.add(company.slug)
            entry = self._entries.get(company.slug) if owner else None
            items.append(self._item(company.slug, company, entry, owner and company.slug in stored))
        items += [self._item(slug, None, self._entries.get(slug), True) for slug in sorted(stored - seen)]
        provider, model = _provider(self.llm)
        return Listing(provider=provider, model=model, companies=items)

    async def _retire_if_replaced(self, entry: _Entry, company: Company | None) -> None:
        """Stop serving stored text once its folder is gone, or the slug now means another folder."""
        served = entry.served
        if served is None or (company is not None and company.root == served.root):
            return
        entry.served = None
        entry.fingerprint = entry.admin = entry.error = None
        entry.unread = []
        entry.users = []
        await _close(served.company)

    async def _find(self, slug: str) -> Company:
        """The folder of that slug. An open company that came from another folder, or has none any more, is closed."""
        company = find_company(await self._companies(), slug)
        entry = self._entries.get(slug)
        if entry is not None and not entry.lock.locked():
            await self._retire_if_replaced(entry, company)
        if company is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, UNKNOWN)
        return company

    async def check(self, slug: str) -> Check:
        company = await self._find(slug)
        entry = self._entries.get(slug)
        if entry is None or entry.served is None:
            # Reading what a closed company has stored would mean opening it.
            return (await self._check_folder(company)).report
        services = entry.served.company.services
        try:
            records = await services.store.list_documents("local")
            overrides = await services.store.list_overrides()
            users = await asyncio.to_thread(manifest_users, company.root)
            live = await build_access_view(services.authz, records, users)
        except Exception as exc:
            log.warning("company_check_failed", slug=slug, error=type(exc).__name__)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE) from None
        result = await check(
            company,
            max_document_bytes=self.settings.max_document_bytes,
            records=records,
            overrides=overrides,
            live=live,
        )
        if result.report.changes is not None:
            result.report.changes.not_loaded = result.report.fingerprint != entry.fingerprint
        return result.report

    async def load(self, slug: str, fingerprint: str) -> Item:
        company = await self._find(slug)
        entry = self._entries.setdefault(slug, _Entry())
        if entry.lock.locked():
            raise HTTPException(status.HTTP_409_CONFLICT, BUSY)
        await entry.lock.acquire()  # free, so this does not yield: two loads cannot both pass the test above
        try:
            result = await self._check_folder(company)
            if result.checked is None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, result.report.problems[0])
            if result.checked.fingerprint != fingerprint:
                raise HTTPException(status.HTTP_409_CONFLICT, CHANGED)
            stored = slug in await self._stored()
            await self._retire_if_replaced(entry, company)
            entry.source = CheckedSource(result.checked)
            entry.error = None
            entry.task = asyncio.create_task(self._load_in_background(slug, entry))
        finally:
            if entry.task is None:
                entry.source = None
                entry.lock.release()
        return self._item(slug, company, entry, stored)

    async def _load_in_background(self, slug: str, entry: _Entry) -> None:
        try:
            await self._load(slug, entry)
        except Exception as exc:
            log.warning("company_load_failed", slug=slug, error=type(exc).__name__)
            entry.error = _sentence(exc)
            if entry.served and entry.hidden:
                entry.error += f" {HIDDEN}"
        finally:
            entry.source = entry.task = None
            entry.lock.release()

    async def _load(self, slug: str, entry: _Entry) -> None:
        """Sync `entry.source` into the company. The caller holds the lock. A first load is served only if it
        succeeds; a company that is already open stays open either way."""
        source = entry.source
        assert source is not None
        served = entry.served
        opened = served.company if served else await self.backend.open(slug, source.checked.root)
        entry.fingerprint = None
        try:
            services = opened.services
            users = await asyncio.to_thread(manifest_users, source.checked.root)
            await services.revocation.audit("demo", "demo_load", f"source:{source.name}")
            entry.hidden |= await _hide_changed(services, source.checked)
            report = await services.ingest.sync(source)
            outcome = load_outcome(report)
            # The check parsed these, so the load ran short of something. What was stored for them is now out of date.
            if surprise := frozenset(u.path for u in outcome.unread) - source.checked.unread:
                await _purge(services, surprise)
                raise LoadFailed(f"{len(surprise)} of the documents could not be read while loading; try again.")
            if not outcome.ok:
                raise LoadFailed(_why_not_loaded(report, outcome))
            entry.users = users
            entry.admin = await _first_admin(services, users)
            entry.unread = outcome.unread
            entry.hidden = False
            entry.fingerprint = source.checked.fingerprint
            if served is None:
                entry.served = _Served(opened, self._company_app(slug, services), source.checked.root)
        finally:
            if entry.served is None:
                entry.unread = []
                await _close(opened)
            elif entry.fingerprint is None:
                with contextlib.suppress(Exception):  # a half-applied reload may have changed the admins
                    entry.admin = await _first_admin(opened.services, entry.users)

    def _company_app(self, slug: str, services: Services) -> FastAPI:
        app = create_app(services=services, settings=services.settings)
        app.include_router(company_router)
        app.state.host = self
        app.state.slug = slug
        return app

    async def reset(self, slug: str, user: str, services: Services) -> Board:
        """Clear the revocations, then run the normal sync: the grants come back from the source, never from here."""
        entry = self._entries[slug]
        if entry.lock.locked():
            raise HTTPException(status.HTTP_409_CONFLICT, BUSY)
        async with entry.lock:
            if entry.served is None or entry.served.company.services is not services:
                raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_OPEN)
            if entry.fingerprint is None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "The last load did not finish; check for changes and load it again."
                )
            company = find_company(await self._companies(), slug)
            result = None if company is None else await self._check_folder(company)
            if result is None or result.checked is None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The source is invalid; nothing was changed")
            if result.checked.fingerprint != entry.fingerprint:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "The folder changed since it was loaded; check for changes first."
                )
            source = CheckedSource(result.checked)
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
                    status.HTTP_422_UNPROCESSABLE_CONTENT, "The source is invalid; nothing was changed"
                ) from None
            try:
                outcome = load_outcome(await services.ingest.sync(source))
                failed = len(outcome.failed)
            except (LockBusy, AclValidationError, SourceUnavailable):
                failed = -1  # the revocations are cleared but the grants are not back: not a clean 409 or 422 any more
            if failed:
                # A board here would read as success while keys are still missing.
                log.warning("demo_reset_incomplete", failed=failed)
                raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "The reset is incomplete; run it again")
            entry.unread = outcome.unread
            return await build_board(services, entry.users)

    async def board(self, slug: str, services: Services) -> Board:
        return await build_board(services, self._entries[slug].users)

    async def delete(self, slug: str) -> Item:
        if not valid_slug(slug):
            raise HTTPException(status.HTTP_404_NOT_FOUND, UNKNOWN)
        company = find_company(await self._companies(), slug)
        if company is None and slug not in await self._stored():
            raise HTTPException(status.HTTP_404_NOT_FOUND, UNKNOWN)
        entry = self._entries.setdefault(slug, _Entry())
        if entry.lock.locked():
            raise HTTPException(status.HTTP_409_CONFLICT, BUSY)
        async with entry.lock:
            # No request is accepted for the company from here on, whether or not the deletion succeeds.
            served, entry.served = entry.served, None
            entry.fingerprint = entry.admin = entry.error = None
            entry.unread = []
            try:
                if served:
                    await served.company.close()
                await self.backend.delete(slug)
            except Exception as exc:
                log.warning("company_delete_failed", slug=slug, error=type(exc).__name__)
                raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, DELETE_FAILED) from None
        return self._item(slug, company, entry, False)

    async def start(self) -> None:
        """Open the bundled sample. Errors are raised, so the demo can say why it did not start."""
        sample = await asyncio.to_thread(sample_company)
        result = await self._check_folder(sample)
        if result.checked is None:
            raise LoadFailed(f"The sample company cannot be opened: {result.report.problems[0]}")
        entry = self._entries.setdefault(sample.slug, _Entry())
        async with entry.lock:
            entry.source = CheckedSource(result.checked)
            try:
                await self._load(sample.slug, entry)
            finally:
                entry.source = None
        assert entry.served is not None
        await _log_llm_startup(entry.served.company.services)

    async def close(self) -> None:
        """Cancel and await running loads, then close the open companies. Safe to run again."""
        tasks = [e.task for e in self._entries.values() if e.task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for entry in self._entries.values():
            served, entry.served = entry.served, None
            if served:
                await _close(served.company)


class CompanyDispatch:
    """Mounted at `/c`: hands `/c/<slug>/...` to that company's app."""

    def __init__(self, host: CompanyHost) -> None:
        self.host = host

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await send({"type": "websocket.close"})
            return
        root = scope.get("root_path", "")
        slug, _, rest = scope["path"][len(root) :].lstrip("/").partition("/")
        app = self.host.served_app(slug)
        # A sync over HTTP would load the folder without a check.
        unchecked = rest.strip("/") == "admin/sync"
        if app is None or unchecked:
            detail = "Not found" if app else NOT_OPEN
            await JSONResponse({"detail": detail}, status.HTTP_404_NOT_FOUND)(scope, receive, send)
            return
        await app({**scope, "root_path": f"{root}/{slug}"}, receive, send)


# ---------------------------------------------------------------- routes
router = APIRouter()  # the outer app
company_router = APIRouter()  # each company's app


def _host(request: Request) -> CompanyHost:
    host: CompanyHost = request.app.state.host
    return host


@router.get("/companies", response_model=Listing)
async def companies(request: Request) -> Listing:
    return await _host(request).listing()


@router.get("/companies/{slug}/check", response_model=Check)
async def check_company(slug: str, request: Request) -> Check:
    return await _host(request).check(slug)


@router.post("/companies/{slug}/load", response_model=Item, status_code=status.HTTP_202_ACCEPTED)
async def load_company(slug: str, body: LoadRequest, request: Request) -> Item:
    return await _host(request).load(slug, body.fingerprint)


@router.delete("/companies/{slug}/data", response_model=Item)
async def delete_company_data(slug: str, request: Request) -> Item:
    return await _host(request).delete(slug)


async def _require_admin(services: Services, user: str, action: str) -> None:
    try:
        await services.revocation.require_admin(user, action)
    except NotAdmin:
        raise FORBIDDEN from None


@company_router.get("/board", response_model=Board)
async def board(user: UserDep, services: ServicesDep, request: Request) -> Board:
    await _require_admin(services, user, "demo_board")
    return await _host(request).board(request.app.state.slug, services)


@company_router.post("/reset", response_model=Board)
async def reset(user: UserDep, services: ServicesDep, request: Request) -> Board:
    await _require_admin(services, user, "demo_reset")
    return await _host(request).reset(request.app.state.slug, user, services)
