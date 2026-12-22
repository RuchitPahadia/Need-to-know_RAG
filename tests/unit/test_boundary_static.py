"""Static (AST) boundary checks over committed source (plan P1-T, D17).

The scanners are plain functions over `(relative path, source text)` so they can be proven on synthetic snippets
(`test_scanner_*`) as well as run over the repository. Rules written ahead of the code they guard (the Gemini eval
judge) are vacuous until that module exists; the scanner tests keep them honest meanwhile.
"""

from __future__ import annotations

import ast
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
PRODUCT_DIRS = ("core", "api", "worker", "cli", "classifier")
SKIP_PARTS = {".venv", ".git", "node_modules", ".cache", "__pycache__", ".mypy_cache", ".ruff_cache", "build", "dist"}
FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def python_files() -> list[tuple[str, str]]:
    """(posix relative path, source) of every committed .py file (git ls-files; rglob outside a git checkout)."""
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout.decode("utf-8")
        rels = [r for r in listed.split("\0") if r]
    except (OSError, subprocess.SubprocessError):
        rels = [p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*.py") if not SKIP_PARTS & set(p.parts)]
    return [(r, (ROOT / r).read_text(encoding="utf-8")) for r in sorted(rels) if (ROOT / r).is_file()]


def in_dirs(rel: str, dirs: tuple[str, ...]) -> bool:
    return PurePosixPath(rel).parts[0] in dirs


def imported_modules(tree: ast.AST) -> Iterator[tuple[str, int, bool]]:
    """(dotted module, line number, inside_function) for every import. `from a import b` also yields `a.b`, because
    `from eval import judge_gemini` imports a submodule."""

    def walk(node: ast.AST, in_func: bool) -> Iterator[tuple[str, int, bool]]:
        for child in ast.iter_child_nodes(node):
            inner = in_func or isinstance(child, FUNCTION_NODES)
            if isinstance(child, ast.Import):
                for alias in child.names:
                    yield alias.name, child.lineno, inner
            elif isinstance(child, ast.ImportFrom):
                base = ("." * child.level) + (child.module or "")
                yield base, child.lineno, inner
                for alias in child.names:
                    yield f"{base}.{alias.name}", child.lineno, inner
            yield from walk(child, inner)

    yield from walk(tree, False)


def root_of(module: str) -> str:
    return module.lstrip(".").split(".", 1)[0]


def string_constants(tree: ast.AST) -> Iterator[tuple[str, int, bool]]:
    def walk(node: ast.AST, in_func: bool) -> Iterator[tuple[str, int, bool]]:
        for child in ast.iter_child_nodes(node):
            inner = in_func or isinstance(child, FUNCTION_NODES)
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                yield child.value, child.lineno, inner
            yield from walk(child, inner)

    yield from walk(tree, False)


# ------------------------------------------------------------------ rules (each returns a list of violations)


def rule_no_remote_llm_sdks(files: list[tuple[str, str]]) -> list[str]:
    """No `google*` or `openai` import in the product packages (the only SDK allowed is the lazy `anthropic`)."""
    bad = []
    for rel, source in files:
        if not in_dirs(rel, PRODUCT_DIRS):
            continue
        for module, lineno, _ in imported_modules(ast.parse(source)):
            root = root_of(module)
            if root == "openai" or root.startswith("google"):
                bad.append(f"{rel}:{lineno} imports {module}")
    return bad


def rule_anthropic_only_lazily_in_core_llm(files: list[tuple[str, str]]) -> list[str]:
    """`anthropic` may be imported only inside a function body of core/llm.py, and nowhere else in the repo's
    non-test code (tests may import it to stub it)."""
    bad = []
    for rel, source in files:
        if rel.startswith("tests/"):
            continue
        for module, lineno, in_func in imported_modules(ast.parse(source)):
            if root_of(module) != "anthropic":
                continue
            if rel != "core/llm.py":
                bad.append(f"{rel}:{lineno} imports {module} (only core/llm.py may)")
            elif not in_func:
                bad.append(f"{rel}:{lineno} imports {module} at module level (must be inside a function)")
    return bad


def rule_no_trust_remote_code(files: list[tuple[str, str]]) -> list[str]:
    """No `trust_remote_code=` keyword, `**{"trust_remote_code": ...}` or `["trust_remote_code"]` anywhere."""
    bad = []
    for rel, source in files:
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.keyword) and node.arg == "trust_remote_code":
                bad.append(f"{rel}:{node.value.lineno} passes trust_remote_code=")
            elif isinstance(node, ast.Dict):
                for key in node.keys:
                    if isinstance(key, ast.Constant) and key.value == "trust_remote_code":
                        bad.append(f"{rel}:{key.lineno} builds a trust_remote_code kwarg")
            elif (
                isinstance(node, ast.Subscript)
                and isinstance(node.slice, ast.Constant)
                and node.slice.value == "trust_remote_code"
            ):
                bad.append(f"{rel}:{node.lineno} sets trust_remote_code")
    return bad


# The plan says "core/ api/ worker/ cli/ classifier/ never import eval". Two pre-existing, intentional uses make the
# literal rule false on main (reported by P1-T): `nkrag eval` in cli/main.py imports the harness inside its command
# function, and classifier/train.py is an offline training script built on the eval corpus. The rule below keeps the
# property that matters, that a serving process never loads the harness, and fails on any new use.
EVAL_ALLOWED_ANYWHERE = frozenset({"classifier/train.py"})  # offline training script; never imported by serving code
EVAL_LAZY_ONLY_DIRS = ("cli",)  # operator commands: import eval inside a function body, never at module level
EVAL_FORBIDDEN_DIRS = ("core", "api", "worker", "classifier")


def is_training_script(rel: str, module: str) -> bool:
    """True if `module`, as imported from file `rel`, is classifier.train (absolute, or relative inside classifier/)."""
    name = module.lstrip(".")
    if name == "classifier.train" or name.startswith("classifier.train."):
        return True
    return module.startswith(".") and rel.startswith("classifier/") and name.split(".", 1)[0] == "train"


def rule_product_never_imports_eval(files: list[tuple[str, str]]) -> list[str]:
    """Serving code must not depend on the evaluation harness (the reverse direction is fine)."""
    bad = []
    for rel, source in files:
        if not in_dirs(rel, PRODUCT_DIRS) or rel in EVAL_ALLOWED_ANYWHERE:
            continue
        for module, lineno, in_func in imported_modules(ast.parse(source)):
            if root_of(module) == "eval":
                if in_dirs(rel, EVAL_LAZY_ONLY_DIRS) and in_func:
                    continue
                bad.append(f"{rel}:{lineno} imports {module}")
            elif is_training_script(rel, module):
                bad.append(f"{rel}:{lineno} imports the training script {module}")
    return bad


def rule_judge_gemini_only_from_the_lazy_registry(files: list[tuple[str, str]]) -> list[str]:
    """`eval.judge_gemini` is reachable only from a function body of eval/judge.py (an import statement or a
    `"eval.judge_gemini"` string for importlib). Tests are exempt. Vacuous until that module exists."""
    bad = []
    for rel, source in files:
        if rel.startswith("tests/") or rel == "eval/judge_gemini.py":
            continue
        tree = ast.parse(source)
        hits: list[tuple[str, int, bool]] = []
        for module, lineno, in_func in imported_modules(tree):
            if module.lstrip(".").endswith("judge_gemini") or module.lstrip(".") == "eval.judge_gemini":
                hits.append((module, lineno, in_func))
        for value, lineno, in_func in string_constants(tree):
            if value in {"eval.judge_gemini", "judge_gemini"}:
                hits.append((value, lineno, in_func))
        for module, lineno, in_func in hits:
            if rel != "eval/judge.py":
                bad.append(f"{rel}:{lineno} references {module} (only eval/judge.py may)")
            elif not in_func:
                bad.append(f"{rel}:{lineno} references {module} outside a function (must be lazy)")
    return bad


# ------------------------------------------------------------------ the repository


@pytest.fixture(scope="module")
def files() -> list[tuple[str, str]]:
    found = python_files()
    assert any(rel == "core/llm.py" for rel, _ in found), "scanner found no source: wrong root?"
    assert len(found) > 50
    return found


def test_no_google_or_openai_imports_in_product_code(files: list[tuple[str, str]]) -> None:
    assert rule_no_remote_llm_sdks(files) == []


def test_anthropic_is_imported_only_inside_a_function_of_core_llm(files: list[tuple[str, str]]) -> None:
    assert rule_anthropic_only_lazily_in_core_llm(files) == []
    # control: the one permitted import really exists, so the rule is exercised (D17)
    source = dict(files)["core/llm.py"]
    assert [m for m, _, f in imported_modules(ast.parse(source)) if m == "anthropic" and f] == ["anthropic"]


def test_no_trust_remote_code_in_any_committed_file(files: list[tuple[str, str]]) -> None:
    assert rule_no_trust_remote_code(files) == []


def test_product_code_never_imports_eval(files: list[tuple[str, str]]) -> None:
    assert rule_product_never_imports_eval(files) == []


def test_judge_gemini_is_imported_only_from_the_lazy_registry(files: list[tuple[str, str]]) -> None:
    assert rule_judge_gemini_only_from_the_lazy_registry(files) == []


# ------------------------------------------------------------------ the scanners themselves (synthetic sources)


def scan(rule: Callable[[list[tuple[str, str]]], list[str]], rel: str, source: str) -> list[str]:
    return rule([(rel, source)])


@pytest.mark.parametrize(
    "source",
    [
        "import openai\n",
        "from openai import AsyncOpenAI\n",
        "import google.generativeai as genai\n",
        "from google import genai\n",
        "from google.genai import types\n",
        "def f():\n    import openai\n",
        "import googleapiclient\n",
    ],
)
def test_scanner_flags_remote_sdk_imports(source: str) -> None:
    assert scan(rule_no_remote_llm_sdks, "core/x.py", source)


@pytest.mark.parametrize("source", ["import httpx\n", "import os\n", "from core import llm\n"])
def test_scanner_accepts_ordinary_imports(source: str) -> None:
    assert scan(rule_no_remote_llm_sdks, "core/x.py", source) == []


def test_scanner_remote_sdk_rule_covers_only_product_dirs() -> None:
    assert scan(rule_no_remote_llm_sdks, "eval/x.py", "import openai\n") == []  # eval/tests are out of scope here
    for d in PRODUCT_DIRS:
        assert scan(rule_no_remote_llm_sdks, f"{d}/x.py", "import openai\n")


def test_scanner_anthropic_rules() -> None:
    lazy = "def build():\n    import anthropic\n    return anthropic\n"
    assert rule_anthropic_only_lazily_in_core_llm([("core/llm.py", lazy)]) == []
    assert rule_anthropic_only_lazily_in_core_llm([("core/llm.py", "import anthropic\n")])
    assert rule_anthropic_only_lazily_in_core_llm([("core/llm.py", "from anthropic import AsyncAnthropic\n")])
    assert rule_anthropic_only_lazily_in_core_llm([("core/llm_local.py", lazy)])
    assert rule_anthropic_only_lazily_in_core_llm([("eval/judge.py", lazy)])
    assert rule_anthropic_only_lazily_in_core_llm([("scripts/x.py", "import anthropic.types\n")])
    assert rule_anthropic_only_lazily_in_core_llm([("tests/unit/test_x.py", "import anthropic\n")]) == []


@pytest.mark.parametrize(
    "source",
    [
        "AutoModel.from_pretrained('x', trust_remote_code=True)\n",
        "AutoModel.from_pretrained('x', trust_remote_code=False)\n",  # even False: the keyword itself is banned
        "load(**{'trust_remote_code': True})\n",
        "kw = {}\nkw['trust_remote_code'] = True\n",
    ],
)
def test_scanner_flags_trust_remote_code(source: str) -> None:
    assert rule_no_trust_remote_code([("scripts/x.py", source)])


def test_scanner_ignores_trust_remote_code_in_prose() -> None:
    prose = '"""Never pass trust_remote_code=True."""\n# trust_remote_code=True is banned\nx = "trust_remote_code"\n'
    assert rule_no_trust_remote_code([("scripts/x.py", prose)]) == []


@pytest.mark.parametrize("source", ["import eval\n", "from eval import harness\n", "from eval.judge import Judge\n"])
def test_scanner_flags_product_importing_eval(source: str) -> None:
    for d in EVAL_FORBIDDEN_DIRS:
        assert rule_product_never_imports_eval([(f"{d}/x.py", source)])
        assert rule_product_never_imports_eval([(f"{d}/x.py", f"def f():\n    {source}")])  # lazy is not enough
    assert rule_product_never_imports_eval([("cli/x.py", source)])  # module level in cli is forbidden
    assert rule_product_never_imports_eval([("cli/x.py", f"def f():\n    {source}")]) == []  # lazy in cli is the CLI
    assert rule_product_never_imports_eval([("classifier/train.py", source)]) == []  # the one offline script
    assert rule_product_never_imports_eval([("eval/x.py", source)]) == []
    assert rule_product_never_imports_eval([("core/x.py", "from classifier.train import main\n")])
    # nothing else, not even classifier/learned.py (loaded by core.services), may import the training script
    assert rule_product_never_imports_eval([("classifier/learned.py", "from classifier.train import main\n")])
    assert rule_product_never_imports_eval([("classifier/learned.py", "from . import train\n")])
    assert rule_product_never_imports_eval([("classifier/learned.py", "from .train import main\n")])
    assert rule_product_never_imports_eval([("classifier/learned.py", "from classifier import train\n")])
    assert rule_product_never_imports_eval([("classifier/learned.py", "from . import heuristic\n")]) == []
    assert rule_product_never_imports_eval([("core/x.py", "result = eval('1')\nimport evaluate_lib\n")]) == []


def test_scanner_judge_gemini_registry_rules() -> None:
    lazy = "def registry():\n    from eval import judge_gemini\n    return judge_gemini\n"
    lazy_str = "import importlib\ndef registry():\n    return importlib.import_module('eval.judge_gemini')\n"
    assert rule_judge_gemini_only_from_the_lazy_registry([("eval/judge.py", lazy)]) == []
    assert rule_judge_gemini_only_from_the_lazy_registry([("eval/judge.py", lazy_str)]) == []
    assert rule_judge_gemini_only_from_the_lazy_registry([("eval/judge.py", "from eval import judge_gemini\n")])
    assert rule_judge_gemini_only_from_the_lazy_registry([("eval/judge.py", "import eval.judge_gemini\n")])
    assert rule_judge_gemini_only_from_the_lazy_registry([("eval/harness.py", lazy)])
    assert rule_judge_gemini_only_from_the_lazy_registry([("eval/harness.py", lazy_str)])
    assert rule_judge_gemini_only_from_the_lazy_registry([("cli/main.py", "from eval.judge_gemini import J\n")])
    assert rule_judge_gemini_only_from_the_lazy_registry([("eval/judge_gemini.py", "import httpx\n")]) == []
    assert rule_judge_gemini_only_from_the_lazy_registry([("tests/eval/test_g.py", lazy)]) == []
    assert rule_judge_gemini_only_from_the_lazy_registry([("eval/judge.py", "import json\n")]) == []


def test_helper_import_walker_reports_relative_and_submodule_imports() -> None:
    tree = ast.parse("from . import a\nfrom .b import c\nimport d.e\n")
    names = [m for m, _, _ in imported_modules(tree)]
    assert names == [".", "..a", ".b", ".b.c", "d.e"]
