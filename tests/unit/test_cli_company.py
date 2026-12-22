"""`nkrag company`: the look without the page. No database is needed for `check`."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest
from typer.testing import CliRunner

import cli.main as cli_main
from api import demo as api_demo
from core import company_stack
from tests.conftest import TEST_KEY, make_settings

runner = CliRunner()


class Stacks:
    """Stands in for `CompanyStacks`: what has stored data, and what was deleted."""

    stored: ClassVar[set[str]] = set()
    deleted: ClassVar[list[str]] = []
    down = False

    def __init__(self, _settings: object) -> None:
        pass

    async def stored_slugs(self) -> set[str]:
        if self.down:
            raise OSError("postgresql://nkrag:hunter2@localhost/nkrag")
        return set(self.stored)

    async def delete(self, slug: str) -> None:
        if self.down:
            raise OSError("postgresql://nkrag:hunter2@localhost/nkrag")
        self.deleted.append(slug)


@pytest.fixture
def companies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    settings = make_settings(companies_dir=str(tmp_path), auth_dev_signing_key=TEST_KEY)
    monkeypatch.setattr(api_demo, "demo_settings", lambda: settings)
    monkeypatch.setattr(cli_main, "configure_logging", lambda *_a, **_k: None)
    # `company` commands must not read the plain settings: APP_ENV unset rejects a dev key.
    monkeypatch.setattr(cli_main, "get_settings", lambda: pytest.fail("plain settings were read"))
    monkeypatch.setattr(company_stack, "CompanyStacks", Stacks)
    Stacks.stored.clear()
    Stacks.deleted.clear()
    Stacks.down = False
    return tmp_path


def folder(root: Path, name: str, acl: str) -> Path:
    (root / name / "docs").mkdir(parents=True)
    (root / name / "acl.yaml").write_text(acl, encoding="utf-8")
    (root / name / "docs" / "a.md").write_text("# Alpha Note\ntext", encoding="utf-8")
    (root / name / "docs" / "b.md").write_text("# Beta Note\ntext", encoding="utf-8")
    return root / name


ACL = """
users: [ada, sam]
admins: [sam]
documents:
  a.md: { viewers: ["user:ada"] }
"""


def test_check_says_who_opens_what(companies: Path) -> None:
    path = folder(companies, "Acme Ltd", ACL)
    for target in ("acme-ltd", str(path)):
        result = runner.invoke(cli_main.app, ["company", "check", target])
        assert result.exit_code == 0, result.output
        assert "Nobody can open:\n  Beta Note" in result.output
        assert "ada: Alpha Note" in result.output
        assert "sam (admin): nothing" in result.output


def test_check_exits_1_on_problems(companies: Path, tmp_path: Path) -> None:
    folder(companies, "acme", ACL.replace("admins: [sam]", "admins: []"))
    result = runner.invoke(cli_main.app, ["company", "check", "acme"])
    assert result.exit_code == 1
    assert "no admin" in result.output
    result = runner.invoke(cli_main.app, ["company", "check", str(tmp_path / "nothing-here")])
    assert result.exit_code == 1
    assert "No company or folder" in result.output


def test_list_marks_stored_data_and_folders_that_are_gone(companies: Path) -> None:
    folder(companies, "acme", ACL)
    Stacks.stored.update({"acme", "old-co"})
    lines = runner.invoke(cli_main.app, ["company", "list"]).output.splitlines()
    assert lines[0].startswith("brackenfold  Brackenfold")  # its name comes from sample_data/company.yaml
    assert lines[1:] == ["acme  acme  [stored data]", "old-co  [stored data, folder gone]"]

    Stacks.down = True
    result = runner.invoke(cli_main.app, ["company", "list"])
    assert result.exit_code == 0
    assert "acme  acme" in result.output
    assert "hunter2" not in result.output


def test_delete_needs_yes_and_a_slug(companies: Path) -> None:
    Stacks.stored.add("acme")
    for args in (["acme"], ["../x", "--yes"]):
        assert runner.invoke(cli_main.app, ["company", "delete", *args]).exit_code == 1
    assert Stacks.deleted == []
    result = runner.invoke(cli_main.app, ["company", "delete", "acme", "--yes"])
    assert result.exit_code == 0, result.output
    assert Stacks.deleted == ["acme"]

    Stacks.down = True
    result = runner.invoke(cli_main.app, ["company", "delete", "acme", "--yes"])
    assert result.exit_code == 1
    assert "hunter2" not in result.output
