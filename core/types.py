"""Domain types shared across core. Plain frozen dataclasses: no framework types leak in here."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

# Identifiers that become OpenFGA object/subject ids. Conservative on purpose: no spaces, '#', ':' or '*'.
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._@-]{0,127}$")


def valid_id(value: str) -> bool:
    return _ID_RE.fullmatch(value) is not None  # fullmatch: "$" would accept a trailing newline


@dataclass(frozen=True, order=True)
class RelTuple:
    """An OpenFGA relationship tuple: `user` has `relation` on `object`."""

    user: str  # 'user:iris', 'user:*', 'group:hr#member', 'folder:local.hr'
    relation: str  # 'viewer', 'owner', 'parent', 'member', 'admin'
    object: str  # 'document:<uuid>', 'group:hr', 'folder:local.hr', 'system:global'


@dataclass(frozen=True)
class AclSpec:
    """A document's access list as the source declares it, normalised to OpenFGA subject strings."""

    viewers: frozenset[str] = frozenset()  # 'user:iris', 'user:*', 'group:hr#member'
    owners: frozenset[str] = frozenset()  # 'user:hana'
    folder: str | None = None  # OpenFGA folder object, e.g. 'folder:local.hr'


@dataclass(frozen=True)
class FolderSpec:
    object: str  # 'folder:local.hr'
    parent: str | None  # parent folder object or None
    viewers: frozenset[str] = frozenset()
    owners: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Principals:
    """Users, groups, folders and admins declared by a source."""

    users: frozenset[str]
    groups: dict[str, frozenset[str]]  # group id -> member subjects ('user:x', 'group:y#member')
    admins: frozenset[str]
    folders: dict[str, FolderSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class SourceDocumentRef:
    source: str
    source_doc_id: str  # path relative to the source root / Drive fileId
    modified_at: datetime | None = None


@dataclass(frozen=True)
class SourceDocument:
    ref: SourceDocumentRef
    title: str
    mime_type: str
    data: bytes
    acl: AclSpec


@dataclass(frozen=True)
class ParsedText:
    text: str
    # (char_start, page_number) for PDFs; empty for formats without pages
    page_starts: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    text: str
    char_start: int
    char_end: int
    token_count: int
    page: int | None = None


@dataclass(frozen=True)
class ChunkRecord:
    chunk: Chunk
    embedding: list[float]
    embedding_model: str
    injection_score: float | None = None


@dataclass(frozen=True)
class DocumentRecord:
    id: UUID
    source: str
    source_doc_id: str
    title: str
    mime_type: str
    content_sha256: str
    acl_sha256: str
    status: str = "active"
    chunk_count: int = 0
    embedding_model: str = ""
    scorer_fingerprint: str = ""  # injection scorer that produced the chunk scores; "" = unknown


@dataclass(frozen=True)
class Candidate:
    """A search hit before its text is loaded: lets post-filtering drop forbidden hits without reading them."""

    chunk_id: UUID
    document_id: UUID
    score: float


@dataclass(frozen=True)
class ChunkHit:
    chunk_id: UUID
    document_id: UUID
    title: str
    text: str
    ordinal: int
    page: int | None
    score: float
    injection_score: float | None = None


@dataclass(frozen=True)
class ViewableDocuments:
    ids: frozenset[UUID]
    truncated: bool  # ListObjects hit its result cap: the set may be incomplete


def document_object(doc_id: UUID) -> str:
    return f"document:{doc_id}"


def user_subject(user_id: str) -> str:
    return f"user:{user_id}"
