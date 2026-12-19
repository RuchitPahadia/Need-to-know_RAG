"""HTTP routes. Thin: authenticate, validate, delegate to core services, map errors."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response, status

from api.deps import ServicesDep, UserDep
from api.schemas import (
    CitationOut,
    DevTokenRequest,
    DevTokenResponse,
    DocumentOut,
    QueryRequest,
    QueryResponse,
    RemoveGroupMemberRequest,
    RevokeDocumentRequest,
    RevokeResponse,
    SyncResponse,
)
from core.revocation import NotAdmin, NotFound, RevokeResult
from core.sources.local import LocalFolderSource
from core.tokens import mint

router = APIRouter()
admin = APIRouter(prefix="/admin")
dev = APIRouter(prefix="/dev")

NOT_FOUND = HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
FORBIDDEN = HTTPException(status.HTTP_403_FORBIDDEN, "Admin access required")


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(services: ServicesDep) -> dict[str, str]:
    await services.store.ping()
    await services.authz.ping()
    return {"status": "ready"}


@router.post("/query", response_model=QueryResponse)
async def query(body: QueryRequest, user: UserDep, services: ServicesDep, response: Response) -> QueryResponse:
    result = await services.answers.answer(user, body.question, body.k)
    response.headers["Server-Timing"] = f"app;dur={result.latency_ms}"
    return QueryResponse(
        query_id=result.query_id,
        answer=result.answer,
        citations=[CitationOut(**c.__dict__) for c in result.citations],
        strategy=result.strategy,
    )


@router.get("/documents/{document_id}", response_model=DocumentOut)
async def get_document(document_id: UUID, user: UserDep, services: ServicesDep) -> DocumentOut:
    try:
        doc = await services.viewable_document(user, document_id)
    except NotFound:
        raise NOT_FOUND from None  # same response for missing and forbidden
    return DocumentOut(id=doc.id, title=doc.title, mime_type=doc.mime_type, source=doc.source)


def _revoke_out(r: RevokeResult) -> RevokeResponse:
    return RevokeResponse(
        revoked=r.revoked, still_has_access=r.still_has_access, access_path=r.access_path, note=r.note
    )


@admin.post("/acl/revoke", response_model=RevokeResponse)
async def revoke_document(body: RevokeDocumentRequest, user: UserDep, services: ServicesDep) -> RevokeResponse:
    try:
        return _revoke_out(await services.revocation.revoke_document(user, body.user_id, body.document_id))
    except NotAdmin:
        raise FORBIDDEN from None
    except NotFound:
        raise NOT_FOUND from None


@admin.post("/groups/remove-member", response_model=RevokeResponse)
async def remove_group_member(body: RemoveGroupMemberRequest, user: UserDep, services: ServicesDep) -> RevokeResponse:
    try:
        return _revoke_out(await services.revocation.remove_group_member(user, body.user_id, body.group))
    except NotAdmin:
        raise FORBIDDEN from None
    except NotFound:
        raise NOT_FOUND from None


@admin.post("/sync", response_model=SyncResponse)
async def sync(user: UserDep, services: ServicesDep, request: Request) -> SyncResponse:
    try:
        await services.revocation.require_admin(user)
    except NotAdmin:
        raise FORBIDDEN from None
    dispatcher = getattr(request.app.state, "dispatcher", None)
    report = await services.ingest.sync(LocalFolderSource(services.settings.local_source_root), dispatcher)
    return SyncResponse(
        upserted=len(report.upserted),
        unchanged=len(report.unchanged),
        deleted=len(report.deleted),
        failed=report.failed,
    )


@dev.post("/token", response_model=DevTokenResponse)
async def dev_token(body: DevTokenRequest, services: ServicesDep) -> DevTokenResponse:
    """Mint a dev token. This route is only mounted when APP_ENV=dev (THREAT_MODEL T10)."""
    try:
        return DevTokenResponse(access_token=mint(body.user_id, services.settings))
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "invalid user id") from None
