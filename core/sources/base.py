"""The `DocumentSource` interface. Sources describe documents and ACLs; they never write tuples themselves."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from core.types import Principals, SourceDocument, SourceDocumentRef


class AclValidationError(Exception):
    """The source's ACL declaration is invalid (unknown principal, bad id). Ingestion fails closed."""


class DocumentSource(Protocol):
    name: str

    def list_documents(self) -> Sequence[SourceDocumentRef]: ...

    def fetch(self, ref: SourceDocumentRef) -> SourceDocument: ...

    def principals(self) -> Principals: ...

    def changes_since(self, cursor: str | None) -> tuple[Sequence[SourceDocumentRef], str]:
        """Documents changed since `cursor` (content or ACL) and the new cursor."""
        ...
