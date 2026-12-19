from __future__ import annotations

from pathlib import Path

import pytest

from core.sources.base import AclValidationError
from core.sources.local import LocalFolderSource
from core.types import SourceDocumentRef

SAMPLE = Path(__file__).resolve().parents[2] / "sample_data"


def test_sample_manifest_loads() -> None:
    src = LocalFolderSource(SAMPLE)
    m = src.load_manifest()
    assert m.principals.admins == {"sam"}
    assert m.principals.groups["all-staff"] >= {"group:engineering#member", "user:sam"}
    assert m.principals.folders["hr"].object == "folder:local.hr"
    paths = {r.source_doc_id for r in src.list_documents()}
    assert "finance/q3-results.pdf" in paths
    assert "hr/salary-bands.md" in paths


def test_documents_inherit_their_folder_and_titles_resolve() -> None:
    src = LocalFolderSource(SAMPLE)
    doc = src.fetch(SourceDocumentRef("local", "hr/salary-bands.md"))
    assert doc.acl.folder == "folder:local.hr"
    assert doc.acl.viewers == {"user:farah"}
    assert doc.title == "Salary Bands 2027 (Confidential)"
    pdf = src.fetch(SourceDocumentRef("local", "finance/q3-results.pdf"))
    assert pdf.title == "Q3 Financial Results (unreleased)"
    assert pdf.acl.viewers == frozenset()


def _write(tmp_path: Path, acl: str) -> LocalFolderSource:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("# A\n\nhello", encoding="utf-8")
    (tmp_path / "acl.yaml").write_text(acl, encoding="utf-8")
    return LocalFolderSource(tmp_path)


@pytest.mark.parametrize(
    "acl",
    [
        "users: [a]\ndocuments:\n  a.md: { viewers: ['user:ghost'] }\n",  # undeclared user
        "users: [a]\ndocuments:\n  a.md: { viewers: ['group:nope'] }\n",  # undeclared group
        "users: [a]\ngroups:\n  g: ['user:*']\n",  # wildcard group membership
        "users: [a]\ndocuments:\n  a.md: { owners: ['user:*'] }\n",  # wildcard owner
        "users: [a]\nadmins: [b]\n",  # admin not a user
        "users: ['Bad Id']\n",  # invalid id
        "- just a list\n",  # wrong shape
        "users: [a]\ndocuments:\n  a.md: { viewers: 'user:a' }\n",  # not a list
    ],
)
def test_invalid_manifests_fail_closed(tmp_path: Path, acl: str) -> None:
    with pytest.raises(AclValidationError):
        _write(tmp_path, acl).load_manifest()


def test_unlisted_documents_get_no_grants(tmp_path: Path) -> None:
    src = _write(tmp_path, "users: [a]\n")
    doc = src.fetch(src.list_documents()[0])
    assert not doc.acl.viewers
    assert not doc.acl.owners
    assert doc.acl.folder is None


def test_paths_cannot_escape_the_root(tmp_path: Path) -> None:
    src = _write(tmp_path, "users: [a]\n")
    (tmp_path / "secret.md").write_text("outside", encoding="utf-8")
    with pytest.raises(AclValidationError):
        src.fetch(SourceDocumentRef("local", "../secret.md"))
