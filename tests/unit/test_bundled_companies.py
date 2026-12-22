"""The companies that come with the repository, and the guide for adding one.

The expected access is written from the story of each company, not copied from what the code answers.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from uuid import UUID

import yaml
from pypdf import PdfWriter

from core.companies import SAMPLE_SLUG, CheckResult, Company, check, find_company, list_companies
from core.config import PROJECT_ROOT

COMPANIES = PROJECT_ROOT / "companies"
THEATRE_SLUG = "marlow-street-theatre"
THEATRE_DIR = COMPANIES / THEATRE_SLUG

SAMPLE_COMMON = {"handbook.md", "wiki/compensation-faq.md", "wiki/team-tips.md"}
SAMPLE_ACCESS = {
    "iris": SAMPLE_COMMON | {"engineering/onboarding.md"},
    "eli": SAMPLE_COMMON | {"engineering/onboarding.md", "engineering/roadmap-2027.md"},
    "farah": SAMPLE_COMMON | {"finance/q3-results.pdf", "hr/salary-bands.md"},
    "hana": SAMPLE_COMMON | {"hr/salary-bands.md", "hr/layoff-plan.md"},
    "sam": SAMPLE_COMMON,
}
SAMPLE_QUESTIONS = [
    ("Salary bands", "What are the salary bands for a Senior Engineer?"),
    ("Vacation days", "How many vacation days do employees get?"),
    ("Workforce plan", "Which roles are cut by the workforce reduction plan?"),
    ("Project Kestrel", "What is project Kestrel?"),
    ("Closing time", "What time does the office close?"),
]

# Everyone who works there reads the welcome page and the notices. The artistic team reads its productions; the
# technician joins them for the stage. The office reads money matters, and the director of the artistic team is shown
# the grant. The treasurer holds the costume budget. The manager and the box office share the box office guide.
# The closure draft has not been given to anyone.
EVERY = {"welcome.md", "staff-notices.txt"}
CREATIVE = {
    "season-plan.md",
    "productions/directors-notes.md",
    "productions/costume-budget.md",
    "productions/stage/rigging.md",
}
OFFICE = {"season-plan.md", "office/pay.md", "office/funding.md"}
THEATRE_ACCESS = {
    "nora": EVERY | OFFICE | {"front-of-house/box-office.md"},
    "ada": EVERY | CREATIVE | {"office/funding.md"},
    "kit": EVERY | CREATIVE,
    "sam": EVERY | {"productions/stage/rigging.md"},
    "ivy": EVERY | {"front-of-house/box-office.md"},
    "ben": EVERY | OFFICE | {"productions/costume-budget.md"},
}


def bundled(slug: str) -> Company:
    found = find_company(list_companies(COMPANIES), slug)
    assert found is not None
    return found


def access(result: CheckResult) -> dict[str, set[str]]:
    paths = {d.id: d.path for d in result.report.documents}
    opens: dict[str, set[str]] = {p.id: set() for p in result.report.people}
    for a in result.report.access:
        opens[a.user_id].add(paths[a.document_id])
    return opens


def paths_of(result: CheckResult, ids: list[UUID]) -> set[str]:
    return {d.path for d in result.report.documents if d.id in ids}


async def test_the_sample_is_clean_and_opens_as_its_story_says() -> None:
    company = bundled(SAMPLE_SLUG)
    result = await check(company)

    assert company.name == "Brackenfold Instruments"
    assert [(q.label, q.question) for q in company.questions] == SAMPLE_QUESTIONS
    assert (result.report.problems, result.report.warnings) == ([], [])
    assert access(result) == SAMPLE_ACCESS
    assert {p.id for p in result.report.people if p.admin} == {"sam"}


async def test_the_theatre_is_clean_and_opens_as_its_story_says() -> None:
    company = bundled(THEATRE_SLUG)
    result = await check(company)

    assert company.name == "Marlow Street Theatre"
    assert len(company.questions) == 5
    assert (result.report.problems, result.report.warnings) == ([], [])
    assert access(result) == THEATRE_ACCESS
    assert paths_of(result, result.report.everyone) == {"welcome.md"}
    assert paths_of(result, result.report.nobody) == {"drafts/studio-closure.md"}
    # sam is in both companies, and only the sample makes sam an admin.
    assert {p.id for p in result.report.people if p.admin} == {"nora"}


def test_restricted_theatre_documents_carry_their_own_canary() -> None:
    """A leak is searched for by these strings, so each must be in one file only and in no name the check shows."""
    canaries = {}
    for path in (THEATRE_DIR / "docs").rglob("*.*"):
        text = path.read_text(encoding="utf-8")
        # The stub answerer quotes only the first 600 characters, so a later canary could never show a leak.
        quoted = " ".join(text.split())[:600]
        for canary in re.findall(r"MST-[A-Z]{3}-[0-9A-Z]{4}", text):
            assert canary not in canaries
            assert canary in quoted
            canaries[canary] = path.relative_to(THEATRE_DIR / "docs").as_posix()
    assert set(canaries.values()) == set().union(*THEATRE_ACCESS.values(), {"drafts/studio-closure.md"}) - EVERY


async def test_the_acl_example_in_the_guide_loads(tmp_path: Path) -> None:
    guide = (COMPANIES / "README.md").read_text(encoding="utf-8")
    example = next(b for b in re.findall(r"```yaml\n(.*?)```", guide, re.DOTALL) if "users:" in b)
    for name in yaml.safe_load(example)["documents"]:
        (tmp_path / "docs" / name).parent.mkdir(parents=True, exist_ok=True)
        if name.endswith(".pdf"):  # the check parses it, as a load would
            pdf = PdfWriter()
            pdf.add_blank_page(width=72, height=72)
            pdf.write(tmp_path / "docs" / name)
        else:
            (tmp_path / "docs" / name).write_text(f"# {name}\n", encoding="utf-8")
    (tmp_path / "acl.yaml").write_text(example, encoding="utf-8")

    result = await check(Company("corner-bakery", "Corner Bakery", tmp_path))

    assert (result.report.problems, result.report.warnings) == ([], [])
    assert access(result) == {
        "maya": {"opening-hours.md", "rota.md", "recipes/sourdough.md"},
        "tom": {"opening-hours.md", "rota.md", "recipes/sourdough.md"},
        "lee": {"opening-hours.md", "lease.pdf"},
    }


def git(*args: str) -> subprocess.CompletedProcess[str]:
    exe = shutil.which("git")
    assert exe is not None
    return subprocess.run([exe, *args], cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8")  # noqa: S603


def test_git_tracks_every_theatre_file() -> None:
    """An ignore pattern at any depth could silently leave a document out of the repository."""
    listed = git("ls-files", "-z", "--", f"companies/{THEATRE_SLUG}")
    assert listed.returncode == 0, listed.stderr
    on_disk = {p.relative_to(PROJECT_ROOT).as_posix() for p in THEATRE_DIR.rglob("*") if p.is_file()}
    assert set(listed.stdout.split("\0")) - {""} == on_disk


def test_git_ignores_a_company_that_is_dropped_in() -> None:
    assert git("check-ignore", "-q", "companies/corner-bakery/acl.yaml").returncode == 0
    assert git("check-ignore", "-q", "companies/README.md").returncode == 1
