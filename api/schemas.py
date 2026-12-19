"""Request/response models. `extra="forbid"`: an identity field in the body is a 422, not silently ignored."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QueryRequest(Strict):
    question: str = Field(min_length=1, max_length=2000)
    k: int = Field(default=5, ge=1, le=20)


class CitationOut(BaseModel):
    handle: str
    document_id: UUID
    title: str
    chunk_ordinal: int
    page: int | None
    snippet: str
    score: float
    injection_flag: bool


class QueryResponse(BaseModel):
    query_id: UUID
    answer: str
    citations: list[CitationOut]
    strategy: Literal["prefilter", "postfilter"]


class DocumentOut(BaseModel):
    id: UUID
    title: str
    mime_type: str
    source: str


class RevokeDocumentRequest(Strict):
    user_id: str = Field(min_length=1, max_length=128)
    document_id: UUID


class RemoveGroupMemberRequest(Strict):
    user_id: str = Field(min_length=1, max_length=128)
    group: str = Field(min_length=1, max_length=128)


class RevokeResponse(BaseModel):
    revoked: bool
    still_has_access: bool
    access_path: Literal["none", "company-wide", "folder", "group"]
    note: str


class SyncResponse(BaseModel):
    upserted: int
    unchanged: int
    deleted: int
    failed: dict[str, str]


class DevTokenRequest(Strict):
    user_id: str = Field(min_length=1, max_length=128)


class DevTokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 (not a secret)
