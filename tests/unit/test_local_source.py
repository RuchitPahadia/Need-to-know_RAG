"""LocalFolderSource: manifest validation, path safety, limits (audit package: sources-parsing)."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from core.parsing import DocumentTooLarge
from core.sources.base import AclValidationError, SourceEntry, SourceUnavailable
from core.sources.local import LocalFolderSource, _is_junction, folder_object
from core.types import AclSpec, SourceDocumentRef

SAMPLE = Path(__file__).resolve().parents[2] / "sample_data"


def test_sample_manifest_loads_without_warnings() -> None:
    snap = LocalFolderSource(SAMPLE).snapshot()
    assert snap.warnings == ()
    assert snap.principals.admins == {"sam"}
    assert snap.principals.groups["all-staff"] >= {"group:engineering#member", "user:sam"}
    assert snap.principals.folders["hr"].object == folder_object("hr")
    assert {"finance/q3-results.pdf", "hr/salary-bands.md"} <= set(snap.entries)


def test_documents_inherit_their_folder_and_titles_resolve() -> None:
    src = LocalFolderSource(SAMPLE)
    snap = src.snapshot()
    bands = snap.entries["hr/salary-bands.md"]
    assert bands.acl.folder == folder_object("hr")
    assert bands.acl.viewers == {"user:farah"}
    assert src.fetch(bands).title == "Salary Bands 2027 (Confidential)"
    pdf = snap.entries["finance/q3-results.pdf"]
    assert src.fetch(pdf).title == "Q3 Financial Results (unreleased)"
    assert pdf.acl.viewers == frozenset()


def _write(tmp_path: Path, acl: str, files: dict[str, str] | None = None) -> LocalFolderSource:
    (tmp_path / "docs").mkdir(exist_ok=True)
    for rel, text in (files or {"a.md": "# A\n\nhello"}).items():
        (tmp_path / "docs" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "docs" / rel).write_text(text, encoding="utf-8")
    (tmp_path / "acl.yaml").write_text(acl, encoding="utf-8")
    return LocalFolderSource(tmp_path)


@pytest.mark.parametrize(
    "acl",
    [
        "- just a list\n",  # wrong shape
        "users: [a]\ndocuments:\n  a.md: { viewers: 'user:a' }\n",  # not a list
        "users: [a]\ndocuments: [a.md]\n",  # section of the wrong type
        "users: [a]\nusers: [b]\n",  # duplicate key: PyYAML would silently keep the last one
        "users: [a\n",  # not YAML
    ],
)
def test_structurally_invalid_manifests_abort(tmp_path: Path, acl: str) -> None:
    with pytest.raises(AclValidationError):
        _write(tmp_path, acl).snapshot()


@pytest.mark.parametrize(
    ("acl", "warning"),
    [
        ("users: [a]\ndocuments:\n  a.md: { viewers: ['user:ghost'] }\n", "user:ghost"),
        ("users: [a]\ndocuments:\n  a.md: { viewers: ['group:nope'] }\n", "group:nope"),
        ("users: [a]\ngroups:\n  g: ['user:*']\n", "user:*"),
        ("users: [a]\ndocuments:\n  a.md: { owners: ['user:*'] }\n", "user:*"),
        ("users: [a]\nadmins: [b]\n", "'b'"),
        ("users: ['Bad Id']\n", "Bad Id"),
        ("users: [a]\ndocuments:\n  a.md: { viewer: ['user:a'] }\n", "viewer"),  # typo'd key
    ],
)
def test_bad_entries_are_dropped_with_a_warning(tmp_path: Path, acl: str, warning: str) -> None:
    """Drop-and-warn, not abort: one typo must not stop every revocation in the same file (audit #fail-stale).
    What is dropped is a grant, never a restriction, so dropping can only make access narrower."""
    snap = _write(tmp_path, acl).snapshot()
    assert any(warning in w for w in snap.warnings), snap.warnings
    entry = snap.entries["a.md"]
    assert "user:ghost" not in entry.acl.viewers
    assert "user:*" not in entry.acl.owners


def test_a_typo_elsewhere_does_not_block_a_revocation(tmp_path: Path) -> None:
    src = _write(
        tmp_path,
        "users: [a, b]\ndocuments:\n  a.md: { viewers: ['user:a', 'user:typo'] }\n",
    )
    assert src.snapshot().entries["a.md"].acl.viewers == {"user:a"}


def test_unlisted_documents_get_no_grants(tmp_path: Path) -> None:
    entry = _write(tmp_path, "users: [a]\n").snapshot().entries["a.md"]
    assert not entry.acl.viewers
    assert not entry.acl.owners
    assert entry.acl.folder is None


def test_missing_docs_dir_is_unavailable_not_empty(tmp_path: Path) -> None:
    """An empty listing would delete every document; a missing root must abort instead."""
    (tmp_path / "acl.yaml").write_text("users: [a]\n", encoding="utf-8")
    with pytest.raises(SourceUnavailable):
        LocalFolderSource(tmp_path).snapshot()


def test_folder_objects_are_injective() -> None:
    """'a/b' and 'a.b' used to collide on folder:local.a.b (audit sources-parsing#1)."""
    assert folder_object("a/b") != folder_object("a.b")
    assert folder_object("a/b").startswith("folder:local.")


def test_paths_cannot_escape_the_root(tmp_path: Path) -> None:
    src = _write(tmp_path, "users: [a]\n")
    (tmp_path / "secret.md").write_text("outside", encoding="utf-8")
    entry = SourceEntry(SourceDocumentRef("local", "../secret.md"), AclSpec())
    with pytest.raises(AclValidationError):
        src.fetch(entry)


def test_declared_paths_must_be_plain_relative(tmp_path: Path) -> None:
    snap = _write(tmp_path, "users: [a]\ndocuments:\n  ../x.md: { viewers: ['user:a'] }\n").snapshot()
    assert any("../x.md" in w for w in snap.warnings)


@pytest.mark.skipif(os.name == "nt" and not hasattr(os, "symlink"), reason="no symlinks")
def test_symlinks_are_skipped(tmp_path: Path) -> None:
    src = _write(tmp_path, "users: [a]\n")
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    try:
        (tmp_path / "docs" / "link.md").symlink_to(outside)
    except OSError:
        pytest.skip("creating symlinks needs extra privileges on this machine")
    snap = src.snapshot()
    assert "link.md" not in snap.entries
    assert any("link.md" in w for w in snap.warnings)


class _FakeStat:
    def __init__(self, attrs: int | None) -> None:
        if attrs is not None:
            self.st_file_attributes = attrs


def test_is_junction_falls_back_when_os_path_lacks_isjunction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python 3.11 has no os.path.isjunction: use the reparse-point attribute instead of raising AttributeError."""
    monkeypatch.delattr(os.path, "isjunction", raising=False)
    monkeypatch.setattr(os, "lstat", lambda _p: _FakeStat(stat.FILE_ATTRIBUTE_REPARSE_POINT | 0x10))
    assert _is_junction("whatever") is True
    monkeypatch.setattr(os, "lstat", lambda _p: _FakeStat(0x10))  # a plain directory
    assert _is_junction("whatever") is False
    monkeypatch.setattr(os, "lstat", lambda _p: _FakeStat(None))  # POSIX: no st_file_attributes, no-op
    assert _is_junction("whatever") is False

    def boom(_p: str) -> _FakeStat:
        raise FileNotFoundError

    monkeypatch.setattr(os, "lstat", boom)
    assert _is_junction("whatever") is False


def test_is_junction_prefers_os_path_isjunction_when_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os.path, "isjunction", lambda _p: True, raising=False)
    assert _is_junction("whatever") is True


def test_listing_works_without_os_path_isjunction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _write(tmp_path, "users: [a]\n", {"sub/b.md": "# B\n\nhi"})
    monkeypatch.delattr(os.path, "isjunction", raising=False)
    assert "sub/b.md" in src.snapshot().entries


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions are Windows-only")
@pytest.mark.parametrize("hide_isjunction", [False, True])
def test_junctioned_directories_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hide_isjunction: bool
) -> None:
    src = _write(tmp_path, "users: [a]\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("secret", encoding="utf-8")
    link = tmp_path / "docs" / "jn"
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True, check=False)  # noqa: S603, S607
    if made.returncode != 0:
        pytest.skip("cannot create a junction here")
    if hide_isjunction:
        monkeypatch.delattr(os.path, "isjunction", raising=False)
    snap = src.snapshot()
    assert "jn/secret.md" not in snap.entries
    assert any("jn" in w for w in snap.warnings)


def test_oversized_documents_are_refused(tmp_path: Path) -> None:
    src = _write(tmp_path, "users: [a]\n", {"big.md": "x" * 5000})
    small = LocalFolderSource(src.root, max_document_bytes=1024)
    with pytest.raises(DocumentTooLarge):
        small.fetch(small.snapshot().entries["big.md"])


def test_bom_is_not_part_of_the_title(tmp_path: Path) -> None:
    src = _write(tmp_path, "users: [a]\n", {"bom.md": "\ufeff# Real Title\n\nbody"})
    assert src.fetch(src.snapshot().entries["bom.md"]).title == "Real Title"


def test_nul_bytes_never_reach_the_store(tmp_path: Path) -> None:
    from core.chunking import chunk_text
    from core.parsing import parse

    src = _write(tmp_path, "users: [a]\n", {"nul.md": "# Ti\x00tle\n\nbody\x00text"})
    doc = src.fetch(src.snapshot().entries["nul.md"])
    assert "\x00" not in doc.title
    assert all("\x00" not in c.text for c in chunk_text(parse(doc.data, doc.mime_type), 60, 10))


@pytest.mark.parametrize(
    ("extra", "tail"),
    [((), "'README', 'b.docx', 'sub/c.DOCX'"), (("d1", "d2", "d3"), "'README', 'b.docx', 'd1', 'd2', 'd3' and 1 more")],
)
def test_files_of_an_unsupported_type_are_named_in_one_warning(
    tmp_path: Path, extra: tuple[str, ...], tail: str
) -> None:
    (tmp_path / "docs" / "sub").mkdir(parents=True)
    for name in ("a.md", "b.docx", "sub/c.DOCX", "README", *extra):
        (tmp_path / "docs" / name).write_text("x", encoding="utf-8")
    (tmp_path / "acl.yaml").write_text("users: [a]\n", encoding="utf-8")
    snap = LocalFolderSource(tmp_path).snapshot()
    assert list(snap.entries) == ["a.md"]
    assert snap.warnings == (f"skipped, because only .txt, .md, .markdown, .pdf files are loaded: {tail}",)
