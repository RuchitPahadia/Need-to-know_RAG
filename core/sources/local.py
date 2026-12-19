"""`LocalFolderSource`: a folder of documents plus an `acl.yaml` manifest (ADR-0008).

Layout::

    <root>/docs/**.{md,txt,pdf}
    <root>/acl.yaml

Manifest::

    users: [iris, eli, farah, hana, sam]
    admins: [sam]
    groups:
      all-staff: ["group:engineering", "group:hr", "user:sam"]
      engineering: ["user:eli"]
    folders:                       # paths relative to docs/; documents inherit from the nearest declared folder
      hr: { viewers: ["group:hr"] }
    documents:
      handbook.md: { viewers: ["user:*"], title: "Employee Handbook" }
      hr/salary-bands.md: { viewers: ["user:farah"] }

Anything referencing an undeclared user or group raises `AclValidationError` (fail closed).
A document not listed gets no direct grants: only folder inheritance, or nobody.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from core.parsing import SUPPORTED_MIME, mime_for
from core.sources.base import AclValidationError
from core.types import AclSpec, FolderSpec, Principals, SourceDocument, SourceDocumentRef, valid_id

_TITLE_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)


@dataclass(frozen=True)
class _DocEntry:
    viewers: frozenset[str]
    owners: frozenset[str]
    title: str | None


@dataclass(frozen=True)
class Manifest:
    principals: Principals
    documents: Mapping[str, _DocEntry]


class LocalFolderSource:
    name = "local"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.docs_dir = self.root / "docs"
        self.acl_path = self.root / "acl.yaml"

    # ---------------------------------------------------------------- manifest
    def load_manifest(self) -> Manifest:
        try:
            raw = yaml.safe_load(self.acl_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise AclValidationError(f"cannot read {self.acl_path.name}: {type(exc).__name__}") from exc
        if not isinstance(raw, dict):
            raise AclValidationError("acl.yaml must be a mapping")

        users = frozenset(_str_list(raw.get("users", []), "users"))
        for u in users:
            _require_id(u, "user")
        group_names = set((raw.get("groups") or {}).keys())
        for g in group_names:
            _require_id(str(g), "group")

        groups: dict[str, frozenset[str]] = {}
        for g, members in (raw.get("groups") or {}).items():
            groups[str(g)] = frozenset(
                _subject(m, users, group_names, allow_wildcard=False, where=f"group {g}")
                for m in _str_list(members, f"groups.{g}")
            )

        admins = frozenset(_str_list(raw.get("admins", []), "admins"))
        for a in admins:
            if a not in users:
                raise AclValidationError(f"admin {a!r} is not a declared user")

        folders: dict[str, FolderSpec] = {}
        folder_paths = sorted(str(p).strip("/") for p in (raw.get("folders") or {}))
        for path in folder_paths:
            spec = (raw.get("folders") or {}).get(path) or (raw.get("folders") or {}).get(path + "/") or {}
            parent = _nearest_folder(PurePosixPath(path).parent, folder_paths)
            folders[path] = FolderSpec(
                object=_folder_object(path),
                parent=_folder_object(parent) if parent else None,
                viewers=frozenset(
                    _subject(v, users, group_names, allow_wildcard=True, where=f"folder {path}")
                    for v in _str_list(spec.get("viewers", []), f"folders.{path}.viewers")
                ),
                owners=frozenset(
                    _owner(o, users, where=f"folder {path}")
                    for o in _str_list(spec.get("owners", []), f"folders.{path}.owners")
                ),
            )

        documents: dict[str, _DocEntry] = {}
        for path, spec in (raw.get("documents") or {}).items():
            spec = spec or {}
            documents[str(path)] = _DocEntry(
                viewers=frozenset(
                    _subject(v, users, group_names, allow_wildcard=True, where=f"document {path}")
                    for v in _str_list(spec.get("viewers", []), f"documents.{path}.viewers")
                ),
                owners=frozenset(
                    _owner(o, users, where=f"document {path}")
                    for o in _str_list(spec.get("owners", []), f"documents.{path}.owners")
                ),
                title=spec.get("title"),
            )

        principals = Principals(users=users, groups=groups, admins=admins, folders=folders)
        return Manifest(principals=principals, documents=documents)

    # ---------------------------------------------------------------- DocumentSource
    def principals(self) -> Principals:
        return self.load_manifest().principals

    def list_documents(self) -> Sequence[SourceDocumentRef]:
        refs: list[SourceDocumentRef] = []
        for path in sorted(self.docs_dir.rglob("*")):
            if path.is_file() and path.suffix.lower() in SUPPORTED_MIME:
                rel = path.relative_to(self.docs_dir).as_posix()
                mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
                refs.append(SourceDocumentRef(source=self.name, source_doc_id=rel, modified_at=mtime))
        return refs

    def fetch(self, ref: SourceDocumentRef, manifest: Manifest | None = None) -> SourceDocument:
        manifest = manifest or self.load_manifest()
        path = (self.docs_dir / ref.source_doc_id).resolve()
        if self.docs_dir.resolve() not in path.parents:
            raise AclValidationError("document path escapes the source root")
        data = path.read_bytes()
        mime = mime_for(ref.source_doc_id)
        entry = manifest.documents.get(ref.source_doc_id, _DocEntry(frozenset(), frozenset(), None))
        folder_path = _nearest_folder(PurePosixPath(ref.source_doc_id).parent, list(manifest.principals.folders))
        acl = AclSpec(
            viewers=entry.viewers,
            owners=entry.owners,
            folder=_folder_object(folder_path) if folder_path else None,
        )
        return SourceDocument(
            ref=ref, title=entry.title or _title(path, data, mime), mime_type=mime, data=data, acl=acl
        )

    def changes_since(self, cursor: str | None) -> tuple[Sequence[SourceDocumentRef], str]:
        # A local folder is cheap to rescan; change detection happens by content/ACL hash in core.ingest.
        return self.list_documents(), datetime.now(tz=UTC).isoformat()


# -------------------------------------------------------------------- helpers
def _str_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise AclValidationError(f"{where} must be a list of strings")
    return value


def _require_id(value: str, kind: str) -> None:
    if not valid_id(value):
        raise AclValidationError(f"invalid {kind} id {value!r}")


def _subject(raw: str, users: frozenset[str], groups: set[str], *, allow_wildcard: bool, where: str) -> str:
    kind, _, ident = raw.partition(":")
    if kind == "user" and ident == "*" and allow_wildcard:
        return "user:*"
    if kind == "user" and ident in users:
        return f"user:{ident}"
    if kind == "group" and ident in groups:
        return f"group:{ident}#member"
    raise AclValidationError(f"unknown principal {raw!r} in {where}")


def _owner(raw: str, users: frozenset[str], *, where: str) -> str:
    kind, _, ident = raw.partition(":")
    if kind == "user" and ident in users:
        return f"user:{ident}"
    raise AclValidationError(f"owners must be declared users; got {raw!r} in {where}")


def _folder_object(path: str) -> str:
    parts = [p.lower() for p in PurePosixPath(path).parts]
    ident = "local." + ".".join(parts)
    if not valid_id(ident):
        raise AclValidationError(f"folder path {path!r} cannot be used as an id")
    return f"folder:{ident}"


def _nearest_folder(directory: PurePosixPath, folder_paths: Sequence[str]) -> str | None:
    declared = set(folder_paths)
    for candidate in [directory, *directory.parents]:
        key = candidate.as_posix()
        if key in ("", "."):
            return None
        if key in declared:
            return key
    return None


def _title(path: Path, data: bytes, mime: str) -> str:
    if mime == "text/markdown":
        m = _TITLE_RE.search(data[:4096].decode("utf-8", errors="ignore"))
        if m:
            return m.group(1).strip()
    return path.stem.replace("-", " ").replace("_", " ").title()
