"""The `DocumentSource` interface. Sources describe documents and ACLs; they never write tuples themselves.

A sync works from one `SourceSnapshot`: principals and every document's ACL, read and validated once,
so all decisions in a sync come from the same view of the source (no per-document re-reads).

Validation policy (fail closed, not fail stale):
- A *structural* problem (unreadable or malformed manifest, missing document root) raises and the
  sync changes nothing: there is no trustworthy view to act on, and acting on a partial view could
  delete everything.
- An *entry-level* problem (unknown user or group, invalid id, admin who is not a user) drops that
  entry and records a warning. Dropping a grant can only make access narrower, so the rest of the
  sync, including every revocation, still runs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from core.types import AclSpec, Principals, SourceDocument, SourceDocumentRef


class AclValidationError(Exception):
    """The source's ACL declaration is structurally invalid. The sync aborts without changing anything."""


class SourceUnavailable(Exception):
    """The source cannot be listed (e.g. the document root is missing). The sync aborts without deleting."""


@dataclass(frozen=True)
class SourceEntry:
    ref: SourceDocumentRef
    acl: AclSpec
    title: str | None = None  # declared title, if any; otherwise resolved from content in fetch()


@dataclass(frozen=True)
class SourceSnapshot:
    principals: Principals
    entries: Mapping[str, SourceEntry]  # source_doc_id -> entry
    warnings: tuple[str, ...] = field(default_factory=tuple)


class DocumentSource(Protocol):
    name: str

    def snapshot(self) -> SourceSnapshot:
        """Principals and every document's ACL, validated. Raises AclValidationError / SourceUnavailable."""
        ...

    def fetch(self, entry: SourceEntry) -> SourceDocument:
        """Read one document's content."""
        ...

    def changes_since(self, cursor: str | None) -> tuple[Sequence[SourceDocumentRef], str]:
        """Documents changed since `cursor` (content or ACL) and the new cursor."""
        ...
