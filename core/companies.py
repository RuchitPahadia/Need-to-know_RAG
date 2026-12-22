"""Demo companies, one folder each (docs/plans/companies.md): the list, the check before one is opened, and the
source that loads exactly what was checked. Nothing here needs a database.

The check builds the tuples with `core.acl` and asks `InMemoryAuthz`, so there is no second copy of the access rules.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import yaml
from pydantic import BaseModel

from core.access_view import Access, AccessView, BoardDocument, Person, build_access_view
from core.acl import apply_overrides, document_tuples, principal_tuples
from core.authz import InMemoryAuthz
from core.config import PROJECT_ROOT, Settings
from core.ingest import SyncReport
from core.parsing import DocumentTooLarge, UnsupportedDocument, parse
from core.sources.base import AclValidationError, SourceEntry, SourceSnapshot, SourceUnavailable
from core.sources.local import DEFAULT_MAX_DOCUMENT_BYTES, LocalFolderSource, _is_junction
from core.types import DocumentRecord, Principals, RelTuple, SourceDocument, document_object

SAMPLE_ROOT = PROJECT_ROOT / "sample_data"
SAMPLE_SLUG = "brackenfold"
SAMPLE_NAME = "Brackenfold"
MAX_SLUG_CHARS = 40
MAX_PEOPLE = 25
MAX_DOCUMENTS = 250
MAX_COMPANY_FILE_BYTES = 64 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_NAME_CHARS = 80
MAX_LABEL_CHARS = 40
MAX_QUESTIONS = 8
MAX_QUESTION_CHARS = 2_000  # the same limit as api.schemas, which core does not import (a test keeps them equal)

_SLUG_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_ANYONE = "~anyone"  # not a valid user id, so only a `user:*` grant can reach it
_UNREAD = tuple(f"{cls.__name__}: " for cls in (UnsupportedDocument, DocumentTooLarge))


class FolderChanged(SourceUnavailable):
    """The folder is no longer what was checked."""


class Question(BaseModel):
    label: str
    question: str


@dataclass(frozen=True)
class Company:
    slug: str  # "" when the folder name has no letter or digit
    name: str
    root: Path
    questions: tuple[Question, ...] = ()
    warnings: tuple[str, ...] = ()  # about company.yaml
    problem: str | None = None  # set when the folder cannot be opened because of its name


class Change(BaseModel):
    user_id: str
    title: str


class Changes(BaseModel):
    people_added: list[str]
    people_removed: list[str]
    documents_added: list[str]
    documents_removed: list[str]
    documents_edited: list[str]
    gained: list[Change]
    lost: list[Change]
    admins_added: list[str]
    admins_removed: list[str]
    # The folder is not what was last loaded in full, which every list above can miss (a group, an admin).
    not_loaded: bool = False


class Check(BaseModel):
    slug: str
    name: str
    fingerprint: str  # "" when the folder could not be read far enough to have one
    can_load: bool
    problems: list[str]
    warnings: list[str]
    people: list[Person]
    documents: list[BoardDocument]
    access: list[Access]
    everyone: list[UUID]
    nobody: list[UUID]
    revoked: int  # grants taken away earlier, as on the board; 0 for a closed company, whose database is not read
    changes: Changes | None


@dataclass(frozen=True)
class Checked:
    """What a passed check saw. `CheckedSource` holds a load to it."""

    root: Path
    max_document_bytes: int
    fingerprint: str
    principals: Principals
    entries: Mapping[str, SourceEntry]
    hashes: Mapping[str, str]  # path -> SHA-256 of the bytes
    titles: Mapping[str, str]  # as they will be stored; only the documents that can be loaded
    oversized: frozenset[str]
    unread: frozenset[str]  # cannot be parsed, so nothing stored under these paths may stay


@dataclass(frozen=True)
class CheckResult:
    report: Check
    checked: Checked | None  # None exactly when `report.can_load` is false


class Unread(BaseModel):
    path: str
    reason: str


@dataclass(frozen=True)
class LoadOutcome:
    unread: list[Unread]  # documents that cannot be parsed; the rest of the company still opens
    failed: list[str]  # paths that make the load or reset fail

    @property
    def ok(self) -> bool:
        return not self.failed


def load_outcome(report: SyncReport) -> LoadOutcome:
    unread: list[Unread] = []
    failed = list(report.in_flight)
    for path, error in report.failed.items():
        if error.startswith(_UNREAD):
            unread.append(Unread(path=path, reason=error.partition(": ")[2]))
        else:
            failed.append(path)
    return LoadOutcome(unread=unread, failed=failed)


# ---------------------------------------------------------------- listing
def slugify(folder_name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", folder_name.lower()).strip("-")[:MAX_SLUG_CHARS].rstrip("-")


def valid_slug(slug: str) -> bool:
    return len(slug) <= MAX_SLUG_CHARS and _SLUG_RE.fullmatch(slug) is not None


def companies_dir(settings: Settings) -> Path:
    return PROJECT_ROOT / settings.companies_dir  # an absolute setting replaces the root


def list_companies(directory: Path, *, sample: Path = SAMPLE_ROOT) -> list[Company]:
    """The bundled sample first, then the direct sub-folders of `directory` by name. Raises OSError when the
    directory cannot be listed: that must not look like every folder being gone."""
    try:
        folders = sorted(
            (p for p in directory.iterdir() if not p.name.startswith((".", "_")) and not _is_link(p) and p.is_dir()),
            key=lambda p: (p.name.lower(), p.name),
        )
    except (FileNotFoundError, NotADirectoryError):
        folders = []
    found = [sample_company(sample)]
    slugs = [slugify(f.name) for f in folders]
    for folder, slug in zip(folders, slugs, strict=True):
        problem = None
        if not slug:
            problem = "The folder name needs at least one letter or digit (a to z, 0 to 9)."
        elif slug == SAMPLE_SLUG:
            problem = f"The bundled sample already uses the name {slug}; rename this folder."
        elif slugs.count(slug) > 1:
            problem = f"Another folder also gives the name {slug}; rename one of them."
        found.append(_company(folder, slug, _printable(folder.name), problem))
    return found


def sample_company(root: Path = SAMPLE_ROOT) -> Company:
    return _company(root, SAMPLE_SLUG, SAMPLE_NAME)


def find_company(companies: Sequence[Company], slug: str) -> Company | None:
    """The first of that slug, so the sample wins over a folder that takes its name."""
    return next((c for c in companies if c.slug == slug and slug), None)


def manifest_users(root: Path) -> list[str]:
    """The people in the order acl.yaml names them. Only for display order: an unreadable manifest gives []."""
    try:
        if _manifest_problem(root / "acl.yaml"):
            return []
        raw = yaml.safe_load((root / "acl.yaml").read_text(encoding="utf-8"))
        return [str(u) for u in raw.get("users", [])]
    except Exception:
        return []


def _is_link(path: Path) -> bool:
    return os.path.islink(path) or _is_junction(str(path))


def _manifest_problem(path: Path) -> str | None:
    """Why acl.yaml must not be loaded at all. An alias repeats a whole list, so a few KB can cost gigabytes."""
    if _is_link(path):
        return "acl.yaml is a link; it must be a real file."
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            return "acl.yaml is over 256 KB."
        events = yaml.parse(path.read_text(encoding="utf-8"), Loader=yaml.SafeLoader)
        if any(isinstance(e, yaml.AliasEvent) for e in events):
            return "acl.yaml uses a YAML alias (*name); write the list out instead."
    except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError):
        return None  # the loader says what is wrong
    return None


def _printable(text: str) -> str:
    """A lone surrogate (YAML accepts "\\ud800") would crash the JSON response."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        return None
    return _printable(value.strip())


def _company_file(path: Path) -> tuple[dict[Any, Any], str | None]:
    """What company.yaml says, or why it is ignored. It is display text only, so the company lists either way."""
    if _is_link(path):
        return {}, "company.yaml is a link and was ignored."
    try:
        if not path.is_file():
            return {}, None
        if path.stat().st_size > MAX_COMPANY_FILE_BYTES:
            return {}, "company.yaml is over 64 KB and was ignored."
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}, "company.yaml could not be read and was ignored."
    if raw is not None and not isinstance(raw, dict):
        return {}, "company.yaml is not a list of settings and was ignored."
    return raw or {}, None


def _company(root: Path, slug: str, default_name: str, problem: str | None = None) -> Company:
    name, questions = default_name, []
    raw, ignored = _company_file(root / "company.yaml")
    warnings = [ignored] if ignored else []
    if raw:
        if "name" in raw:
            given = _text(raw["name"], MAX_NAME_CHARS)
            if given is None:
                warnings.append(f"The name in company.yaml must be text of at most {MAX_NAME_CHARS} characters.")
            name = given or name
        items = raw.get("questions") or []
        if not isinstance(items, list) or len(items) > MAX_QUESTIONS:
            warnings.append(f"company.yaml needs a list of at most {MAX_QUESTIONS} questions; they were ignored.")
            items = []
        for number, item in enumerate(items, start=1):
            entry = item if isinstance(item, dict) else {}
            label = _text(entry.get("label"), MAX_LABEL_CHARS)
            question = _text(entry.get("question"), MAX_QUESTION_CHARS)
            if label is None or question is None:
                warnings.append(
                    f"Question {number} in company.yaml was ignored: it needs a label of at most "
                    f"{MAX_LABEL_CHARS} characters and a question of at most {MAX_QUESTION_CHARS}."
                )
            else:
                questions.append(Question(label=label, question=question))
    return Company(slug, name, root, tuple(questions), tuple(warnings), problem)


# ---------------------------------------------------------------- the checked source
class CheckedSource(LocalFolderSource):
    """A folder that gives out only what was checked; any difference raises `FolderChanged`.

    Make a new one for each load or reset: `progress` counts what this one has fetched.
    """

    def __init__(self, checked: Checked) -> None:
        super().__init__(checked.root, max_document_bytes=checked.max_document_bytes)
        self.checked = checked
        self._fetched: set[str] = set()

    @property
    def progress(self) -> tuple[int, int]:
        """(different documents fetched, documents that can be loaded). A new document is fetched twice."""
        loadable = self.checked.entries.keys() - self.checked.unread  # the count the check showed
        return len(self._fetched & loadable), len(loadable)

    def snapshot(self) -> SourceSnapshot:
        if _is_link(self.docs_dir):
            raise FolderChanged("the docs folder was replaced by a link")
        try:
            snap = super().snapshot()
        except Exception as exc:
            raise FolderChanged("the folder can no longer be read; check it again") from exc
        # Not modified_at: OneDrive changes it without changing the file.
        if snap.principals != self.checked.principals or _declared(snap.entries) != _declared(self.checked.entries):
            raise FolderChanged("acl.yaml or the list of documents changed since the check")
        return snap

    def fetch(self, entry: SourceEntry) -> SourceDocument:
        path = entry.ref.source_doc_id
        self._fetched.add(path)
        try:
            doc = super().fetch(entry)
        except DocumentTooLarge:
            if path in self.checked.oversized:
                raise
            raise FolderChanged(f"{path!r} changed since the check") from None
        except (OSError, AclValidationError) as exc:
            raise FolderChanged(f"{path!r} changed since the check") from exc
        if hashlib.sha256(doc.data).hexdigest() != self.checked.hashes.get(path):
            raise FolderChanged(f"{path!r} changed since the check")
        return doc


def _declared(entries: Mapping[str, SourceEntry]) -> dict[str, tuple[Any, str | None]]:
    return {path: (e.acl, e.title) for path, e in entries.items()}


# ---------------------------------------------------------------- check
async def check(
    company: Company,
    *,
    max_document_bytes: int = DEFAULT_MAX_DOCUMENT_BYTES,
    records: Sequence[DocumentRecord] = (),
    overrides: frozenset[RelTuple] | set[RelTuple] = frozenset(),
    live: AccessView | None = None,
) -> CheckResult:
    """Who would be able to open what. For a company with stored data pass every record of its "local" source
    (deleted ones too) and its overrides; for an open company also the live access view, which gives `changes`."""
    # A thread with its own loop: reading the files and InMemoryAuthz would both hold up the server's loop.
    return await asyncio.to_thread(_check, company, max_document_bytes, records, set(overrides), live)


def _check(
    company: Company,
    max_document_bytes: int,
    records: Sequence[DocumentRecord],
    overrides: set[RelTuple],
    live: AccessView | None,
) -> CheckResult:
    problems = [company.problem] if company.problem else []
    warnings = list(company.warnings)

    def blocked() -> CheckResult:
        report = Check(
            slug=company.slug,
            name=company.name,
            fingerprint="",
            can_load=False,
            problems=problems,
            warnings=[_printable(w) for w in warnings],
            people=[],
            documents=[],
            access=[],
            everyone=[],
            nobody=[],
            revoked=len(overrides),
            changes=None,
        )
        return CheckResult(report, None)

    listed = len(problems)
    source = LocalFolderSource(company.root, max_document_bytes=max_document_bytes)
    try:
        if not source.acl_path.is_file():
            problems.append("acl.yaml is missing.")
        if _is_link(source.docs_dir):
            problems.append("The docs folder is a link; it must be a real folder.")
        elif not source.docs_dir.is_dir():
            problems.append("The docs folder is missing.")
    except OSError:
        problems.append("The folder could not be read.")
        return blocked()
    if manifest_problem := _manifest_problem(source.acl_path):
        problems.append(manifest_problem)
    if len(problems) > listed:
        return blocked()
    try:
        snap = source.snapshot()
    except (AclValidationError, SourceUnavailable) as exc:
        problems.append(_printable(f"The folder cannot be used: {exc}."))
        return blocked()
    except Exception as exc:  # PyYAML and the loader raise other types on odd input
        problems.append(f"The folder cannot be used: acl.yaml or docs could not be read ({type(exc).__name__}).")
        return blocked()
    warnings += snap.warnings
    principals = snap.principals
    if len(principals.users) > MAX_PEOPLE:
        problems.append(f"There are {len(principals.users)} people; the page can show at most {MAX_PEOPLE}.")
    if len(snap.entries) > MAX_DOCUMENTS:
        problems.append(f"There are {len(snap.entries)} documents; the page can show at most {MAX_DOCUMENTS}.")
    if len(principals.users) > MAX_PEOPLE or len(snap.entries) > MAX_DOCUMENTS:
        return blocked()
    if not principals.users:
        problems.append("There are no people: list them under users in acl.yaml.")
    if not snap.entries:
        problems.append("There are no documents: put .md, .txt or .pdf files in docs.")
    if not principals.admins:
        problems.append("There is no admin: list at least one of the users under admins in acl.yaml.")

    stored = {r.source_doc_id: r for r in records}
    current: list[DocumentRecord] = []
    hashes: dict[str, str] = {}
    titles: dict[str, str] = {}
    oversized: set[str] = set()
    unread: set[str] = set()
    tuples = apply_overrides(principal_tuples(principals), overrides)
    for path, entry in sorted(snap.entries.items()):
        reason = None
        try:
            try:
                doc = source.fetch(entry)
            except DocumentTooLarge:
                with (source.docs_dir / path).open("rb") as f:
                    sha = hashlib.file_digest(f, "sha256").hexdigest()
                oversized.add(path)
                unread.add(path)
                warnings.append(f"{path} is over the limit of {max_document_bytes} bytes and will not be loaded.")
            else:
                title, sha = doc.title, hashlib.sha256(doc.data).hexdigest()
                try:
                    parse(doc.data, doc.mime_type)  # as the load will, so the check shows only what can load
                except UnsupportedDocument as exc:
                    reason = str(exc)
        except (OSError, AclValidationError):
            problems.append(_printable(f"{path} could not be read."))
            continue
        hashes[path] = sha
        if path in oversized:
            continue
        if reason:
            unread.add(path)
            warnings.append(f"{path} will not be loaded: {reason}.")
            continue
        # A stored document keeps its id, because revocations name it. A new one gets an id from its path.
        titles[path] = title
        doc_id = stored[path].id if path in stored else uuid5(NAMESPACE_URL, f"{company.slug}:{path}")
        current.append(DocumentRecord(doc_id, source.name, path, _printable(title), "", sha, ""))
        tuples |= apply_overrides(document_tuples(doc_id, entry.acl), overrides)

    view, everyone = asyncio.run(_access(tuples, current, manifest_users(company.root)))
    opened = {a.document_id for a in view.access}
    fingerprint = _fingerprint(principals, snap.entries, hashes)
    report = Check(
        slug=company.slug,
        name=company.name,
        fingerprint=fingerprint,
        can_load=not problems,
        problems=problems,
        warnings=[_printable(w) for w in warnings],
        people=view.people,
        documents=view.documents,
        access=view.access,
        everyone=[d.id for d in view.documents if d.id in everyone],
        nobody=[d.id for d in view.documents if d.id not in opened],
        revoked=len(overrides),
        changes=None if live is None else _changes(live, view, stored, hashes),
    )
    checked = Checked(
        company.root,
        max_document_bytes,
        fingerprint,
        principals,
        snap.entries,
        hashes,
        titles,
        frozenset(oversized),
        frozenset(unread),
    )
    return CheckResult(report, None if problems else checked)


async def _access(
    tuples: set[RelTuple], records: Sequence[DocumentRecord], users: Sequence[str]
) -> tuple[AccessView, set[UUID]]:
    authz = InMemoryAuthz()
    await authz.write(writes=sorted(tuples))
    view = await build_access_view(authz, records, users)
    # batch_check, not check: past the model's depth limit it answers no, where check raises.
    public = await authz.batch_check(_ANYONE, "viewer", [document_object(r.id) for r in records])
    everyone = {r.id for r in records if public[document_object(r.id)]}
    return view, everyone


def _fingerprint(principals: Principals, entries: Mapping[str, SourceEntry], hashes: Mapping[str, str]) -> str:
    used = {
        "users": sorted(principals.users),
        "admins": sorted(principals.admins),
        "groups": {g: sorted(m) for g, m in principals.groups.items()},
        "folders": {
            p: [f.object, f.parent, sorted(f.viewers), sorted(f.owners)] for p, f in principals.folders.items()
        },
        "documents": {
            p: [e.title, sorted(e.acl.viewers), sorted(e.acl.owners), e.acl.folder, hashes.get(p)]
            for p, e in entries.items()
        },
    }
    return hashlib.sha256(json.dumps(used, sort_keys=True).encode("ascii")).hexdigest()


def _changes(
    live: AccessView, new: AccessView, stored: Mapping[str, DocumentRecord], hashes: Mapping[str, str]
) -> Changes:
    """What loading would change. Documents are matched by id, which a stored document keeps."""
    old_docs = {d.path: d for d in live.documents}
    new_docs = {d.path: d for d in new.documents}
    old_people = {p.id for p in live.people}
    new_people = {p.id for p in new.people}
    titles = {d.id: d.title for d in [*live.documents, *new.documents]}
    before = {(a.user_id, a.document_id) for a in live.access}
    after = {(a.user_id, a.document_id) for a in new.access}

    def changes(pairs: set[tuple[str, UUID]]) -> list[Change]:
        ordered = sorted(pairs, key=lambda p: (p[0], titles[p[1]], str(p[1])))
        return [Change(user_id=user, title=titles[doc]) for user, doc in ordered]

    return Changes(
        people_added=sorted(new_people - old_people),
        people_removed=sorted(old_people - new_people),
        documents_added=sorted(d.title for p, d in new_docs.items() if p not in old_docs),
        documents_removed=sorted(d.title for p, d in old_docs.items() if p not in new_docs),
        documents_edited=sorted(
            d.title
            for p, d in new_docs.items()
            if p in old_docs and p in stored and (stored[p].content_sha256 != hashes[p] or old_docs[p].title != d.title)
        ),
        gained=changes(after - before),
        lost=changes(before - after),
        # Someone who joins or leaves is listed as such, not as a change of admin.
        admins_added=sorted(_admins(new) - _admins(live) - (new_people - old_people)),
        admins_removed=sorted(_admins(live) - _admins(new) - (old_people - new_people)),
    )


def _admins(view: AccessView) -> set[str]:
    return {p.id for p in view.people if p.admin}
