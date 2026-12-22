"""`LocalFolderSource`: a folder of documents plus an `acl.yaml` manifest (ADR-0008).

Layout::

    <root>/docs/**.{md,txt,pdf}
    <root>/acl.yaml

Manifest::

    users: [iris, eli, farah, hana, sam]      # the active users; removing someone here offboards them
    admins: [sam]
    groups:
      all-staff: ["group:engineering", "group:hr", "user:sam"]
      engineering: ["user:eli"]
    folders:                       # paths relative to docs/; documents inherit from the nearest declared folder
      hr: { viewers: ["group:hr"] }
    documents:
      handbook.md: { viewers: ["user:*"], title: "Employee Handbook" }
      hr/salary-bands.md: { viewers: ["user:farah"] }

Validation follows core/sources/base.py: structural errors abort the sync, entry-level errors drop the
entry (never widening access) and are reported as warnings. A document not listed gets no direct
grants: only folder inheritance, or nobody.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from core.parsing import SUPPORTED_MIME, DocumentTooLarge, mime_for
from core.sources.base import AclValidationError, SourceEntry, SourceSnapshot, SourceUnavailable
from core.types import AclSpec, FolderSpec, Principals, SourceDocument, SourceDocumentRef, valid_id

_TITLE_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_TOP_LEVEL = {"users", "admins", "groups", "folders", "documents"}
_SPEC_KEYS = {"viewers", "owners", "title"}
DEFAULT_MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
MAX_NAMED_FILES = 5  # in one warning


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys (PyYAML silently keeps the last one)."""


def _construct_mapping(loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise AclValidationError(f"duplicate key {key!r} in acl.yaml (line {key_node.start_mark.line + 1})")
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


@dataclass
class _Builder:
    warnings: list[str] = field(default_factory=list)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def _is_junction(path: str) -> bool:
    """True for an NTFS junction. `os.path.isjunction` is 3.12+; on 3.11 fall back to the reparse-point attribute.

    A no-op (False) where neither exists, e.g. POSIX on 3.11. Symlinks are checked separately by the caller.
    """
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(path))
    try:
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)


class LocalFolderSource:
    name = "local"

    def __init__(self, root: str | Path, *, max_document_bytes: int = DEFAULT_MAX_DOCUMENT_BYTES) -> None:
        self.root = Path(root)
        self.docs_dir = self.root / "docs"
        self.acl_path = self.root / "acl.yaml"
        self.max_document_bytes = max_document_bytes

    # ---------------------------------------------------------------- snapshot
    def snapshot(self) -> SourceSnapshot:
        if not self.docs_dir.is_dir():
            raise SourceUnavailable(f"document root {self.docs_dir.name!r} is missing or not a directory")
        raw = self._load_yaml()
        b = _Builder()
        for key in sorted(set(raw) - _TOP_LEVEL, key=str):
            b.warn(f"unknown top-level key {key!r} ignored")

        users = frozenset(u for u in _str_list(raw.get("users"), "users") if _check_id(b, u, "user"))
        groups_raw = _mapping(raw.get("groups"), "groups")
        group_names = {str(g) for g in groups_raw if _check_id(b, str(g), "group")}

        groups: dict[str, frozenset[str]] = {}
        for g in sorted(group_names):
            members = _str_list(groups_raw[g], f"groups.{g}")
            groups[g] = frozenset(
                s for m in members if (s := _subject(b, m, users, group_names, wildcard=False, where=f"group {g}"))
            )

        admins: set[str] = set()
        for a in _str_list(raw.get("admins"), "admins"):
            if a in users:
                admins.add(a)
            else:
                b.warn(f"admin {a!r} is not a declared user; ignored")

        folders_raw = _mapping(raw.get("folders"), "folders")
        folder_paths: dict[str, Any] = {}
        for key, spec in folders_raw.items():
            path = _norm_path(b, str(key), "folder")
            if path is not None:
                folder_paths[path] = spec
        folders: dict[str, FolderSpec] = {}
        for path in sorted(folder_paths):
            spec = _spec(b, folder_paths[path], f"folders.{path}")
            parent = _nearest_folder(PurePosixPath(path).parent, folder_paths)
            folders[path] = FolderSpec(
                object=folder_object(path),
                parent=folder_object(parent) if parent else None,
                viewers=_subjects(b, spec.get("viewers"), users, group_names, f"folder {path}"),
                owners=_owners(b, spec.get("owners"), users, f"folder {path}"),
            )
            if not (self.docs_dir / path).is_dir():
                b.warn(f"folder {path!r} is declared but does not exist")

        on_disk = self._list_files(b)
        doc_specs: dict[str, dict[str, Any]] = {}
        for key, spec in _mapping(raw.get("documents"), "documents").items():
            path = _norm_path(b, str(key), "document")
            if path is None:
                continue
            doc_specs[path] = _spec(b, spec, f"documents.{path}")
            if path not in on_disk:
                b.warn(f"document {path!r} is declared but does not exist")

        entries: dict[str, SourceEntry] = {}
        for rel, mtime in on_disk.items():
            spec = doc_specs.get(rel, {})
            folder = _nearest_folder(PurePosixPath(rel).parent, folders)
            title = spec.get("title")
            entries[rel] = SourceEntry(
                ref=SourceDocumentRef(source=self.name, source_doc_id=rel, modified_at=mtime),
                acl=AclSpec(
                    viewers=_subjects(b, spec.get("viewers"), users, group_names, f"document {rel}"),
                    owners=_owners(b, spec.get("owners"), users, f"document {rel}"),
                    folder=folder_object(folder) if folder else None,
                ),
                title=str(title) if isinstance(title, str) and title.strip() else None,
            )

        principals = Principals(users=users, groups=groups, admins=frozenset(admins), folders=folders)
        return SourceSnapshot(principals=principals, entries=entries, warnings=tuple(b.warnings))

    def _load_yaml(self) -> dict[str, Any]:
        try:
            text = self.acl_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise AclValidationError(f"cannot read {self.acl_path.name}: {type(exc).__name__}") from exc
        try:
            raw = yaml.load(text, Loader=_StrictLoader) or {}  # noqa: S506 (SafeLoader subclass)
        except yaml.YAMLError as exc:
            where = _place(exc)
            message = f"{self.acl_path.name} is not valid YAML{where}"
            raise AclValidationError(message) from exc
        if not isinstance(raw, dict):
            raise AclValidationError("acl.yaml must be a mapping")
        return raw

    def _list_files(self, b: _Builder) -> dict[str, datetime]:
        """Regular files under docs/, never following symlinks or junctions (THREAT_MODEL T13)."""
        root = self.docs_dir.resolve()
        found: dict[str, datetime] = {}
        unsupported: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            keep = []
            for d in sorted(dirnames):
                full = os.path.join(dirpath, d)
                if os.path.islink(full) or _is_junction(full):
                    b.warn(f"skipped linked directory {_rel(root, full)!r}")
                else:
                    keep.append(d)
            dirnames[:] = keep
            for f in sorted(filenames):
                full = os.path.join(dirpath, f)
                rel = _rel(root, full)
                suffix = Path(f).suffix.lower()
                if not _encodable(rel):  # it cannot be stored, shown or hashed
                    b.warn(f"skipped {rel!r}: the name is not valid text")
                    continue
                if suffix not in SUPPORTED_MIME:
                    unsupported.append(rel)
                    continue
                if os.path.islink(full):
                    b.warn(f"skipped symlink {rel!r}")
                    continue
                if root not in Path(full).resolve().parents:
                    b.warn(f"skipped {rel!r}: resolves outside the document root")
                    continue
                found[rel] = datetime.fromtimestamp(os.stat(full).st_mtime, tz=UTC)
        if unsupported:
            more = len(unsupported) - MAX_NAMED_FILES
            names = ", ".join(repr(name) for name in sorted(unsupported)[:MAX_NAMED_FILES])
            names += f" and {more} more" if more > 0 else ""
            b.warn(f"skipped, because only {', '.join(SUPPORTED_MIME)} files are loaded: {names}")
        return found

    def fetch(self, entry: SourceEntry) -> SourceDocument:
        ref = entry.ref
        root = self.docs_dir.resolve()
        path = (root / ref.source_doc_id).resolve()
        if root not in path.parents or (root / ref.source_doc_id).is_symlink():
            raise AclValidationError("document path escapes the source root")
        size = path.stat().st_size
        if size > self.max_document_bytes:
            raise DocumentTooLarge(f"document is {size} bytes; the limit is {self.max_document_bytes}")
        data = path.read_bytes()
        mime = mime_for(ref.source_doc_id)
        # NUL is not storable in Postgres text (audit postgres-store#2); titles are capped for display.
        title = (entry.title or _title(path, data, mime)).replace("\x00", "")[:300] or path.name
        title = title.encode("utf-8", "replace").decode("utf-8")  # YAML accepts a lone surrogate, Postgres does not
        return SourceDocument(ref=ref, title=title, mime_type=mime, data=data, acl=entry.acl)

    def changes_since(self, cursor: str | None) -> tuple[Sequence[SourceDocumentRef], str]:
        # A local folder is cheap to rescan; change detection is by content hash and tuple diff in core.ingest.
        return [e.ref for e in self.snapshot().entries.values()], datetime.now(tz=UTC).isoformat()


# -------------------------------------------------------------------- helpers
def folder_object(path: str) -> str:
    """Injective folder id: a hash of the exact path. Readable ids ('local.hr') collided for 'a/b' vs 'a.b'
    and for paths differing only in case, merging the two folders' grants (audit sources-parsing#1)."""
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:32]
    return f"folder:local.{digest}"


def _place(exc: yaml.YAMLError) -> str:
    """Where the parser stopped, without quoting the file. An unclosed bracket is noticed later than it opened."""
    mark = getattr(exc, "problem_mark", None)
    if mark is None:
        return ""
    where = f" at line {mark.line + 1}, column {mark.column + 1}"
    start = getattr(exc, "context_mark", None)
    if start is not None and start.line != mark.line:
        where += f" (in the part that started at line {start.line + 1})"
    return where


def _encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _rel(root: Path, full: str) -> str:
    return Path(full).relative_to(root).as_posix()


def _norm_path(b: _Builder, raw: str, kind: str) -> str | None:
    path = raw.strip().strip("/")
    parts = PurePosixPath(path).parts
    if not path or "\\" in path or any(p in ("", ".", "..") for p in parts):
        b.warn(f"{kind} path {raw!r} is not a plain relative path; ignored")
        return None
    return path


def _mapping(value: Any, where: str) -> dict[Any, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AclValidationError(f"{where} must be a mapping")
    return value


def _spec(b: _Builder, value: Any, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AclValidationError(f"{where} must be a mapping")
    for key in sorted(set(value) - _SPEC_KEYS, key=str):
        b.warn(f"unknown key {key!r} in {where} ignored")
    return value


def _str_list(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise AclValidationError(f"{where} must be a list of strings")
    return value


def _check_id(b: _Builder, value: str, kind: str) -> bool:
    if valid_id(value):
        return True
    b.warn(f"invalid {kind} id {value!r} ignored")
    return False


def _subject(
    b: _Builder, raw: str, users: frozenset[str], groups: set[str], *, wildcard: bool, where: str
) -> str | None:
    kind, _, ident = raw.partition(":")
    if kind == "user" and ident == "*":
        if wildcard:
            return "user:*"
        b.warn(f"'user:*' is not allowed in {where}; ignored")
        return None
    if kind == "user" and ident in users:
        return f"user:{ident}"
    if kind == "group" and ident in groups:
        return f"group:{ident}#member"
    b.warn(f"unknown principal {raw!r} in {where} ignored")
    return None


def _subjects(b: _Builder, value: Any, users: frozenset[str], groups: set[str], where: str) -> frozenset[str]:
    out = (_subject(b, v, users, groups, wildcard=True, where=where) for v in _str_list(value, f"{where} viewers"))
    return frozenset(s for s in out if s)


def _owners(b: _Builder, value: Any, users: frozenset[str], where: str) -> frozenset[str]:
    out: set[str] = set()
    for raw in _str_list(value, f"{where} owners"):
        kind, _, ident = raw.partition(":")
        if kind == "user" and ident in users:
            out.add(f"user:{ident}")
        else:
            b.warn(f"owners must be declared users; {raw!r} in {where} ignored")
    return frozenset(out)


def _nearest_folder(directory: PurePosixPath, folder_paths: Any) -> str | None:
    for candidate in [directory, *directory.parents]:
        key = candidate.as_posix()
        if key in ("", "."):
            return None
        if key in folder_paths:
            return key
    return None


def _title(path: Path, data: bytes, mime: str) -> str:
    if mime == "text/markdown":
        m = _TITLE_RE.search(data[:4096].decode("utf-8-sig", errors="ignore"))
        if m:
            return m.group(1).strip()
    return path.stem.replace("-", " ").replace("_", " ").title()
