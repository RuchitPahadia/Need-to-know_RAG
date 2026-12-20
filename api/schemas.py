"""Request/response models. `extra="forbid"`: an identity field in the body is a 422, not silently ignored."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_QUESTION_CHARS = 2_000
MAX_K = 20


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QueryRequest(Strict):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    k: int = Field(default=5, ge=1, le=MAX_K)

    @field_validator("question")
    @classmethod
    def _encodable(cls, v: str) -> str:
        try:
            v.encode("utf-8")  # a lone surrogate (JSON "\ud800") would crash the embedder (audit robustness#12)
        except UnicodeEncodeError:
            raise ValueError("question must be valid Unicode text") from None
        if not v.strip():
            raise ValueError("question must not be blank")
        return v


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
    still_has_access: bool | None
    access_path: Literal["none", "company-wide", "folder", "group", "unknown"]
    note: str


class SyncResponse(BaseModel):
    """Counts only: paths can double as titles of documents the admin cannot view (audit privacy#1).
    Operators see per-document detail through `nkrag sync`."""

    upserted: int
    acl_updated: int
    unchanged: int
    deleted: int
    in_flight: int
    failed: int
    warnings: int


class DevTokenRequest(Strict):
    user_id: str = Field(min_length=1, max_length=128)


class DevTokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 (not a secret)
