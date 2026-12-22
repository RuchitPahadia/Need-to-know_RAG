"""Company folders: the list, the check before one is opened, and the source held to that check."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from api.schemas import MAX_QUESTION_CHARS as API_MAX_QUESTION_CHARS
from core import companies as companies_mod
from core.access_view import AccessView, build_access_view
from core.companies import (
    MAX_QUESTION_CHARS,
    SAMPLE_ROOT,
    CheckedSource,
    CheckResult,
    Company,
    FolderChanged,
    check,
    find_company,
    list_companies,
    load_outcome,
    manifest_users,
    slugify,
    valid_slug,
)
from core.ingest import SyncReport, safe_error
from core.parsing import DocumentTooLarge, UnsupportedDocument
from core.services import Services
from tests.conftest import SAMPLE_ALLOWED, make_settings, memory_services

ACL = """
users: [ada, bo, zed]
admins: [zed]
groups:
  team: ["user:ada"]
folders:
  inner: { viewers: ["group:team"] }
documents:
  all.md: { viewers: ["user:*"] }
  bo.md: { viewers: ["user:bo"] }
"""
DOCS = {
    "all.md": "# All\nfor everyone",
    "bo.md": "# Bo\nfor bo",
    "inner/team.md": "# Team\nplan",
    "draft.md": "# Draft",
}


def write(root: Path, acl: str = ACL, docs: dict[str, str] | None = None) -> Path:
    for path, text in (DOCS if docs is None else docs).items():
        (root / "docs" / path).parent.mkdir(parents=True, exist_ok=True)
        (root / "docs" / path).write_text(text, encoding="utf-8")
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "acl.yaml").write_text(acl, encoding="utf-8")
    return root


def company(root: Path) -> Company:
    return Company("acme", "Acme", root)


def opens(result: CheckResult) -> dict[str, set[str]]:
    paths = {d.id: d.path for d in result.report.documents}
    out: dict[str, set[str]] = {p.id: set() for p in result.report.people}
    for a in result.report.access:
        out[a.user_id].add(paths[a.document_id])
    return out


async def load(services: Services, result: CheckResult) -> SyncReport:
    assert result.checked is not None, result.report.problems
    return await services.ingest.sync(CheckedSource(result.checked))


async def recheck(services: Services, root: Path) -> CheckResult:
    """The check of an open company, as the server makes it."""
    records = await services.store.list_documents("local")
    live: AccessView = await build_access_view(services.authz, records, manifest_users(root))
    return await check(company(root), records=records, overrides=await services.store.list_overrides(), live=live)


# ---------------------------------------------------------------- check
async def test_the_check_of_the_sample_matches_the_oracle_and_the_live_board(services: Services) -> None:
    sample = list_companies(Path("does-not-exist"))[0]
    result = await check(sample)
    report = result.report
    assert (report.slug, report.name, report.can_load, report.problems, report.warnings) == (
        "brackenfold",
        "Brackenfold Instruments",
        True,
        [],
        [],
    )
    assert opens(result) == SAMPLE_ALLOWED
    assert report.changes is None
    assert report.nobody == []
    titles = {d.id: d.path for d in report.documents}
    assert [titles[d] for d in report.everyone] == ["handbook.md"]

    live = await build_access_view(
        services.authz, await services.store.list_documents("local"), manifest_users(SAMPLE_ROOT)
    )
    assert report.people == live.people
    paths = {d.id: d.path for d in live.documents}
    assert {(a.user_id, titles[a.document_id], tuple(a.via)) for a in report.access} == {
        (a.user_id, paths[a.document_id], tuple(a.via)) for a in live.access
    }


async def test_everyone_nobody_and_problems_that_block(tmp_path: Path) -> None:
    result = await check(company(write(tmp_path / "a")))
    path = {d.id: d.path for d in result.report.documents}
    assert [path[d] for d in result.report.everyone] == ["all.md"]
    assert [path[d] for d in result.report.nobody] == ["draft.md"]
    assert opens(result) == {"ada": {"all.md", "inner/team.md"}, "bo": {"all.md", "bo.md"}, "zed": {"all.md"}}

    for name, acl, expected in [
        ("noadmin", "users: [ada]\n", "There is no admin"),
        ("nopeople", "users: []\n", "There are no people"),
        ("badyaml", "users: [ada\n", "cannot be used"),
        ("badkey", "{{x}}: 1\n", "acl.yaml"),
        ("baddate", "users: [ada]\nadmins: 2026-13-45\n", "acl.yaml"),
        ("many", f"users: [{', '.join(f'u{i}' for i in range(26))}]\n", "at most 25"),
    ]:
        blocked = await check(company(write(tmp_path / name, acl)))
        assert (blocked.report.can_load, blocked.checked) == (False, None), name
        assert any(expected in p for p in blocked.report.problems), (name, blocked.report.problems)

    empty = await check(company(write(tmp_path / "nodocs", docs={})))
    assert any("no documents" in p for p in empty.report.problems)
    missing = await check(company(tmp_path / "gone"))
    assert missing.report.problems == ["acl.yaml is missing.", "The docs folder is missing."]


async def test_nesting_past_the_depth_limit_gives_nobody_access_instead_of_failing(tmp_path: Path) -> None:
    chain = "".join(f'  g{i}: ["group:g{i + 1}"]\n' for i in range(30))
    acl = (
        f'users: [ada]\nadmins: [ada]\ngroups:\n{chain}  g30: ["user:ada"]\n'
        'documents:\n  deep.md: { viewers: ["group:g0"] }\n'
    )
    result = await check(company(write(tmp_path, acl, {"deep.md": "# Deep"})))
    assert result.report.everyone == []
    assert result.report.nobody == [d.id for d in result.report.documents]


async def test_an_oversized_file_is_a_warning_and_stays_unread(tmp_path: Path) -> None:
    root = write(tmp_path, docs={**DOCS, "big.md": "x" * 2000})
    result = await check(company(root), max_document_bytes=1024)
    assert result.report.can_load
    assert any("big.md is over the limit" in w for w in result.report.warnings)
    services = memory_services(make_settings())
    outcome = load_outcome(await load(services, result))
    assert outcome.ok
    assert [u.path for u in outcome.unread] == ["big.md"]


async def test_the_fingerprint_follows_content_and_rules_but_not_times(tmp_path: Path) -> None:
    root = write(tmp_path)
    first = (await check(company(root))).report.fingerprint
    os.utime(root / "docs" / "all.md", (1, 1))
    assert (await check(company(root))).report.fingerprint == first
    write(root, docs={"all.md": "# All\nedited"})
    second = (await check(company(root))).report.fingerprint
    write(root, ACL.replace('bo.md: { viewers: ["user:bo"] }', "bo.md: {}"), docs={})
    assert len({first, second, (await check(company(root))).report.fingerprint}) == 3


async def test_changes_show_what_loading_would_do_and_keep_taken_keys_away(tmp_path: Path) -> None:
    root = write(tmp_path)
    services = memory_services(make_settings())
    assert load_outcome(await load(services, await check(company(root)))).ok

    unchanged = (await recheck(services, root)).report.changes
    assert unchanged is not None
    assert not any(unchanged.model_dump().values()), unchanged

    records = {r.source_doc_id: r for r in await services.store.list_documents("local")}
    await services.revocation.revoke_document("zed", "bo", records["bo.md"].id)
    await services.revocation.remove_group_member("zed", "ada", "team")
    taken = await recheck(services, root)
    assert taken.report.changes is not None
    assert taken.report.changes.gained == []
    assert opens(taken)["bo"] == {"all.md"}
    assert opens(taken)["ada"] == {"all.md"}

    write(
        root, ACL.replace("[ada, bo, zed]", "[ada, bo, cy, zed]"), docs={"all.md": "# All\nedited", "new.md": "# New"}
    )
    (root / "docs" / "draft.md").unlink()
    changes = (await recheck(services, root)).report.changes
    assert changes is not None
    assert (changes.people_added, changes.people_removed) == (["cy"], [])
    assert (changes.documents_added, changes.documents_removed) == (["New"], ["Draft"])
    assert changes.documents_edited == ["All"]
    assert [(c.user_id, c.title) for c in changes.gained] == [("cy", "All")]
    assert changes.lost == []


async def test_a_document_that_comes_back_does_not_gain_a_taken_key(tmp_path: Path) -> None:
    root = write(tmp_path)
    services = memory_services(make_settings())
    await load(services, await check(company(root)))
    records = {r.source_doc_id: r for r in await services.store.list_documents("local")}
    await services.revocation.revoke_document("zed", "bo", records["bo.md"].id)
    (root / "docs" / "bo.md").unlink()
    await load(services, await check(company(root)))
    write(root)
    changes = (await recheck(services, root)).report.changes
    assert changes is not None
    assert changes.documents_added == ["Bo"]
    assert changes.gained == []


# ---------------------------------------------------------------- the checked source
@pytest.mark.parametrize("edit", ["content", "rule", "new file", "removed file", "broken manifest", "no docs"])
async def test_the_checked_source_refuses_any_difference(tmp_path: Path, edit: str) -> None:
    root = write(tmp_path)
    result = await check(company(root))
    services = memory_services(make_settings())
    if edit == "content":
        (root / "docs" / "draft.md").write_text("# Draft\nedited", encoding="utf-8")
    elif edit == "rule":
        write(root, ACL.replace('["user:bo"]', '["user:*"]'), docs={})
    elif edit == "new file":
        (root / "docs" / "extra.md").write_text("x", encoding="utf-8")
    elif edit == "removed file":
        (root / "docs" / "draft.md").unlink()
    elif edit == "broken manifest":
        (root / "acl.yaml").write_text("users: [ada", encoding="utf-8")
    else:
        (root / "docs").rename(root / "elsewhere")

    if edit == "content":  # only the one file differs, so the sync reports it rather than raising
        outcome = load_outcome(await load(services, result))
        assert outcome.failed == ["draft.md"]
        assert not outcome.ok
        assert await services.store.get_document("local", "draft.md") is None
    else:
        with pytest.raises(FolderChanged):
            await load(services, result)
        assert await services.store.list_documents("local") == []


async def test_an_edit_in_the_middle_of_a_load_fails_it(tmp_path: Path) -> None:
    root = write(tmp_path)
    result = await check(company(root))
    assert result.checked is not None

    class EditsWhileLoading(CheckedSource):
        def fetch(self, entry: Any) -> Any:
            doc = super().fetch(entry)
            write(root, ACL.replace('["user:bo"]', "[]"), docs={})
            return doc

    services = memory_services(make_settings())
    outcome = load_outcome(await services.ingest.sync(EditsWhileLoading(result.checked)))
    assert not outcome.ok


async def test_progress_counts_each_document_once(tmp_path: Path) -> None:
    result = await check(company(write(tmp_path)))
    assert result.checked is not None
    source = CheckedSource(result.checked)
    assert source.progress == (0, 4)
    await memory_services(make_settings()).ingest.sync(source)
    assert source.progress == (4, 4)


def test_load_outcome_separates_unparseable_documents_from_failures() -> None:
    report = SyncReport(
        failed={
            "a.pdf": safe_error(UnsupportedDocument("could not parse PDF (X)")),
            "b.md": safe_error(DocumentTooLarge("too big")),
            "c.md": safe_error(FolderChanged("changed")),
            "d.md": safe_error(RuntimeError("secret")),
        },
        in_flight=["e.md"],
    )
    outcome = load_outcome(report)
    assert [(u.path, u.reason) for u in outcome.unread] == [("a.pdf", "could not parse PDF (X)"), ("b.md", "too big")]
    assert sorted(outcome.failed) == ["c.md", "d.md", "e.md"]


# ---------------------------------------------------------------- listing
@pytest.mark.parametrize(
    ("folder", "slug"),
    [
        ("Marlow Street Theatre", "marlow-street-theatre"),
        ("A&B__Co.", "a-b-co"),
        ("x" * 39 + " y", "x" * 39),
        ("é", ""),
    ],
)
def test_slugify(folder: str, slug: str) -> None:
    assert slugify(folder) == slug
    assert valid_slug(slug) is bool(slug)


def test_the_list_marks_clashes_and_skips_what_is_not_a_company(tmp_path: Path) -> None:
    for name in ("Two Words", "two-words", "Brackenfold", "___", "(((", ".hidden", "_off", "fine"):
        (tmp_path / name).mkdir()
    (tmp_path / "file.txt").write_text("x", encoding="utf-8")
    found = list_companies(tmp_path)
    assert (found[0].slug, found[0].root, found[0].problem) == ("brackenfold", SAMPLE_ROOT, None)
    assert [(c.name, c.slug, c.problem is None) for c in found[1:]] == [
        ("(((", "", False),
        ("Brackenfold", "brackenfold", False),
        ("fine", "fine", True),
        ("Two Words", "two-words", False),
        ("two-words", "two-words", False),
    ]
    assert find_company(found, "brackenfold") is found[0]
    assert find_company(found, "") is None
    assert find_company(found, "nope") is None
    assert [c.slug for c in list_companies(tmp_path / "missing")] == ["brackenfold"]


def _junction(link: Path, target: Path) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)  # noqa: S603, S607


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions")
async def test_junctions_are_never_followed(tmp_path: Path) -> None:
    other = write(tmp_path / "other")
    listing = tmp_path / "companies"
    listing.mkdir()
    root = listing / "acme"
    root.mkdir()
    for link, target in [(listing / "linked", other), (root / "docs", other / "docs")]:
        _junction(link, target)
    (root / "acl.yaml").write_text(ACL, encoding="utf-8")
    assert [c.slug for c in list_companies(listing)] == ["brackenfold", "acme"]
    result = await check(company(root))
    assert result.report.problems == ["The docs folder is a link; it must be a real folder."]


def test_company_yaml_is_display_text_with_limits(tmp_path: Path) -> None:
    def listed(text: str) -> Company:
        (tmp_path / "acme").mkdir(exist_ok=True)
        (tmp_path / "acme" / "company.yaml").write_text(text, encoding="utf-8")
        return list_companies(tmp_path)[1]

    good = listed('name: Acme Ltd\nquestions:\n  - { label: Next, question: "What next?" }\n')
    assert (good.name, [q.label for q in good.questions], good.warnings) == ("Acme Ltd", ["Next"], ())
    long_name = listed(f"name: {'n' * 81}\n")
    assert long_name.name == "acme"
    assert len(long_name.warnings) == 1
    bad_items = listed(
        f"questions:\n  - {{ label: {'l' * 41}, question: q }}\n  - {{ label: ok, question: {'q' * 2001} }}\n"
        "  - text\n  - { label: ok, question: fine }\n"
    )
    assert [q.question for q in bad_items.questions] == ["fine"]
    assert len(bad_items.warnings) == 3
    many = listed("questions:\n" + "  - { label: a, question: b }\n" * 9)
    assert many.questions == ()
    assert len(many.warnings) == 1
    for text in ("name: [\n", "- a list\n", "{{x}}: 1\n", "#" * (64 * 1024 + 1)):
        broken = listed(text)
        assert (broken.name, len(broken.warnings), broken.problem) == ("acme", 1, None), text[:20]
    assert listed('name: "\\ud800"\n').name == "?"


async def test_the_check_does_not_hold_up_the_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import threading

    release = threading.Event()
    real = companies_mod._check

    def slow(*args: Any) -> Any:
        assert release.wait(5)
        return real(*args)

    monkeypatch.setattr(companies_mod, "_check", slow)
    task = asyncio.create_task(check(company(write(tmp_path))))
    await asyncio.sleep(0)
    release.set()  # only reachable if the loop is still free
    assert (await task).report.can_load


def test_the_question_limit_is_the_api_limit() -> None:
    assert MAX_QUESTION_CHARS == API_MAX_QUESTION_CHARS


async def test_a_file_that_cannot_be_parsed_is_warned_and_left_out_of_the_check(tmp_path: Path) -> None:
    root = write(tmp_path)
    (root / "docs" / "broken.pdf").write_bytes(b"not a pdf")
    (root / "docs" / "latin.md").write_bytes(b"caf\xe9")
    result = await check(company(root))
    assert result.report.can_load
    assert {d.path for d in result.report.documents} == set(DOCS)
    for path in ("broken.pdf", "latin.md"):
        assert any(w.startswith(f"{path} ") and "will not be loaded" in w for w in result.report.warnings)


async def test_a_yaml_mistake_is_placed(tmp_path: Path) -> None:
    result = await check(company(write(tmp_path, "users: [ada\nadmins: [ada]\n")))
    [problem] = result.report.problems
    assert "not valid YAML at line 2, column 7" in problem
    assert "started at line 1" in problem


@pytest.mark.parametrize(
    "acl",
    ["a: &a [x]\ngroups: {g: *a, h: *a}\nusers: [ada]\n", "users: [ada]\n#" + "x" * 300_000],
    ids=["alias", "too-big"],
)
async def test_a_manifest_that_could_blow_up_is_not_read(tmp_path: Path, acl: str) -> None:
    root = write(tmp_path, acl)
    result = await check(company(root))
    assert not result.report.can_load
    assert result.report.warnings == []
    assert any("acl.yaml" in p for p in result.report.problems)
    assert manifest_users(root) == []


async def test_lone_surrogates_in_names_and_titles_do_not_break_the_check(tmp_path: Path) -> None:
    root = write(tmp_path, ACL.replace('bo.md: { viewers: ["user:bo"] }', 'bo.md: { title: "bad \\ud800" }'))
    try:
        (root / "docs" / "bad\udcff.md").write_text("# Odd", encoding="utf-8")
    except (OSError, UnicodeError):
        pytest.skip("this file system refuses the name")
    result = await check(company(root))
    result.report.model_dump_json()
    assert result.report.can_load
    assert any("name" in w and "skipped" in w for w in result.report.warnings)
    services = memory_services(make_settings())
    assert load_outcome(await load(services, result)).ok
    titles = [d.title for d in await services.store.list_documents("local")]
    assert "bad ?" in titles


@pytest.mark.parametrize("name", ["acl.yaml", "company.yaml"])
async def test_linked_settings_files_are_not_followed(tmp_path: Path, name: str) -> None:
    write(tmp_path / "acme")
    (tmp_path / "acme" / "company.yaml").write_text("name: Real Acme\n", encoding="utf-8")
    other = write(tmp_path / "evil")
    (other / name).unlink(missing_ok=True)
    try:
        (other / name).symlink_to(tmp_path / "acme" / name)
    except OSError:
        pytest.skip("no right to make symlinks")
    listed = find_company(list_companies(tmp_path), "evil")
    assert listed is not None
    assert listed.name == "evil"
    result = await check(listed)
    said = result.report.problems if name == "acl.yaml" else result.report.warnings
    assert any(name in s and "link" in s for s in said)


async def test_progress_does_not_count_what_the_check_left_out(tmp_path: Path) -> None:
    root = write(tmp_path)
    (root / "docs" / "broken.pdf").write_bytes(b"not a pdf")
    result = await check(company(root))
    assert result.checked is not None
    source = CheckedSource(result.checked)
    assert source.progress == (0, len(result.report.documents))
    await memory_services(make_settings()).ingest.sync(source)
    assert source.progress == (len(result.report.documents),) * 2
