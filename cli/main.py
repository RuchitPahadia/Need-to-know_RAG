"""`nkrag` CLI. Every Makefile target is a thin wrapper around one of these commands,
so Windows users without `make` can run `uv run nkrag <command>` directly."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import subprocess
import sys
import webbrowser
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

import typer
from pydantic import ValidationError

from api.schemas import MAX_K, MAX_QUESTION_CHARS
from core.authz_setup import init_authz_store as init_authz_store  # eval/harness.py imports it from here
from core.config import PROJECT_ROOT, Settings, get_settings
from core.logging import configure_logging

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Need-to-Know RAG operations")
overrides_app = typer.Typer(no_args_is_help=True, help="Admin revocation overrides (acl_overrides)")
app.add_typer(overrides_app, name="overrides")
company_app = typer.Typer(no_args_is_help=True, help="Demo companies, one folder each (docs/plans/companies.md)")
app.add_typer(company_app, name="company")
T = TypeVar("T")

# Anchored to the project root, like core.config's env files: running from another directory must not
# write a second .env.local that the app never reads (audit config#0).
ENV_LOCAL = PROJECT_ROOT / ".env.local"
SAMPLE_DATA = PROJECT_ROOT / "sample_data"


@app.callback()
def _root(ctx: typer.Context) -> None:
    """Need-to-Know RAG operations."""
    # `demo` and `company` build their own settings: plain ones default to prod, which rejects a configured dev key.
    if ctx.invoked_subcommand not in ("demo", "company"):
        configure_logging(get_settings().log_level)


def run(coro: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine on a selector loop on Windows (psycopg's async mode does not support Proactor).
    asyncio.Runner(loop_factory=...) also works on Python 3.11, unlike asyncio.run(loop_factory=...)."""
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=factory) as runner:
        return runner.run(coro)


def _fresh_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()


def _fail(message: str) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(1)


@app.command()
def migrate() -> None:
    """Apply database migrations (alembic upgrade head)."""
    raise SystemExit(subprocess.call([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=PROJECT_ROOT))


def write_env_local(values: dict[str, str], path: Path = ENV_LOCAL) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    kept = [ln for ln in lines if ln.split("=", 1)[0].strip() not in values]
    kept += [f"{k}={v}" for k, v in values.items()]
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")


@app.command("init-authz")
def init_authz(name: str = "nkrag") -> None:
    """Create the OpenFGA store, upload the model, and record the ids in .env.local."""
    store_id, model_id = init_authz_store(_fresh_settings(), name=name)
    write_env_local({"OPENFGA_STORE_ID": store_id, "OPENFGA_AUTHORIZATION_MODEL_ID": model_id})
    typer.echo(f"OpenFGA store {store_id}, model {model_id} (written to {ENV_LOCAL})")


async def _sync(root: str) -> dict[str, Any]:
    from core.services import open_services
    from core.sources.local import LocalFolderSource

    settings = _fresh_settings()
    async with open_services(settings, need_llm=False) as services:
        source = LocalFolderSource(root, max_document_bytes=settings.max_document_bytes)
        await services.revocation.audit("cli", "sync", f"source:{source.name}")
        report = await services.ingest.sync(source)
    return {
        "upserted": report.upserted,
        "acl_updated": report.acl_updated,
        "unchanged": len(report.unchanged),
        "deleted": report.deleted,
        "in_flight": report.in_flight,
        "failed": report.failed,
        "warnings": report.warnings,
        "revoked_tuples": report.revoked_tuples,
    }


@app.command()
def sync(root: str = typer.Option(None, help="Source root (default: LOCAL_SOURCE_ROOT)")) -> None:
    """Ingest a local folder source inline (no queue)."""
    from core.sources.base import AclValidationError, SourceUnavailable
    from core.store import LockBusy

    root = root or get_settings().local_source_root
    try:
        result = run(_sync(str(Path(root) if Path(root).is_absolute() else PROJECT_ROOT / root)))
    except LockBusy:
        raise _fail("A sync of this source is already running.") from None
    except (AclValidationError, SourceUnavailable) as exc:
        raise _fail(f"Source rejected, nothing changed: {exc}") from None
    typer.echo(json.dumps(result, indent=2))
    if result["failed"]:
        raise typer.Exit(1)


@app.command()
def seed(root: str = typer.Option(str(SAMPLE_DATA), help="Source root to ingest")) -> None:
    """Make sure the OpenFGA store exists and runs the *current* model, then ingest inline.

    The store is reused if it still exists (a recorded id goes stale when an in-memory OpenFGA restarts,
    audit operability#3), and authz/model.json is always uploaded, so a model change takes effect."""
    init_authz()
    sync(root)


@app.command()
def token(user: str = typer.Option(..., "--user"), ttl: int = 3600) -> None:
    """Mint a dev bearer token (APP_ENV=dev only) and print a ready-to-run curl example."""
    from core.tokens import mint

    tok = mint(user, get_settings(), ttl_s=ttl)
    typer.echo(tok)
    typer.echo(
        f"\ncurl -s localhost:8000/query -H 'Authorization: Bearer {tok}' "
        "-H 'Content-Type: application/json' -d '{\"question\": \"How many vacation days do I get?\"}'",
        err=True,
    )


def _settings_or_fail() -> Settings:
    """Fresh settings, or a clean exit 1 naming the invalid fields (the validators' messages carry no values)."""
    from cli.llm_tools import settings_error_lines

    try:
        return _fresh_settings()
    except ValidationError as exc:
        raise _fail("\n".join(settings_error_lines(exc))) from None


async def _ask(settings: Settings, user: str, question: str, k: int) -> tuple[Any, str, str | None]:
    from core.services import open_services

    async with open_services(settings, need_llm=True) as services:
        answer = await services.answers.answer(user, question, k)
        model = getattr(services.llm, "model", None)
        return answer, str(getattr(services.llm, "name", "unknown")), model if isinstance(model, str) else None


@app.command()
def ask(
    question: str = typer.Argument(..., help="The question to ask (at most 2000 characters)"),
    user: str = typer.Option(..., "--user", help="A user from the source's acl.yaml, e.g. iris, eli, farah, hana, sam"),
    k: int = typer.Option(4, "--k", min=1, max=MAX_K, help="Chunks to retrieve"),
) -> None:
    """Ask a question as one of the sample users, through the full pipeline (retrieval, authz, LLM). No HTTP, no token.

    Uses the LLM configured by LLM_PROVIDER/LLM_*: the extractive stub by default, the local model with
    LLM_PROVIDER=openai_compat. Needs the stack from `docs/WINDOWS.md` (Postgres + OpenFGA) and a prior `nkrag seed`."""
    from cli import llm_tools
    from core.llm import LLMUnavailable
    from core.llm_local import security_warnings

    llm_tools.use_utf8_output()
    settings = _settings_or_fail()
    question = question.strip()
    if not question or len(question) > MAX_QUESTION_CHARS:
        raise typer.BadParameter(f"the question must be 1-{MAX_QUESTION_CHARS} characters", param_hint="QUESTION")
    root = Path(settings.local_source_root)
    users = llm_tools.sample_users((root if root.is_absolute() else PROJECT_ROOT / root) / "acl.yaml")
    if users is not None and user not in users:
        raise typer.BadParameter(f"unknown user; valid users: {', '.join(users)}", param_hint="--user")
    if not settings.openfga_store_id or not settings.openfga_authorization_model_id:
        raise _fail("OPENFGA_STORE_ID and OPENFGA_AUTHORIZATION_MODEL_ID must be set (run `nkrag seed` first)")
    for warning in security_warnings(settings):
        typer.echo(f"WARNING: {warning}", err=True)
    if settings.llm_provider == "stub":
        typer.echo("note: LLM_PROVIDER=stub, so the answer is extractive; set LLM_PROVIDER=openai_compat", err=True)
    try:
        result, provider, model = run(_ask(settings, user, question, k))
    except LLMUnavailable:
        raise _fail("LLM unavailable: is the model server running? Try `nkrag llm-check`.") from None
    citations = [
        llm_tools.AskedCitation(c.handle, c.title, c.chunk_ordinal, c.injection_flag) for c in result.citations
    ]
    for line in llm_tools.format_answer(
        result.answer,
        citations,
        latency_ms=result.latency_ms,
        provider=provider,
        model=model,
        quarantined=result.quarantined,
    ):
        typer.echo(line)


@app.command("llm-check")
def llm_check() -> None:
    """Check the configured LLM server: reachable, model pulled, and warn about risky settings. Exit 1 if not ready."""
    from cli import llm_tools

    llm_tools.use_utf8_output()
    result = run(llm_tools.llm_check(_settings_or_fail()))
    for line in result.lines:
        typer.echo(line)
    for warning in result.warnings:
        typer.echo(f"WARNING: {warning}", err=True)
    if not result.ok:
        raise typer.Exit(1)


async def _resolve_doc(services: Any, doc: str) -> UUID:
    try:
        return UUID(doc)
    except ValueError:
        rec = await services.store.get_document("local", doc)
        if rec is None:
            raise typer.BadParameter(f"no document {doc!r}") from None
        return UUID(str(rec.id))


async def _revoke(user: str, doc: str | None, group: str | None) -> dict[str, Any]:
    from core.services import open_services

    async with open_services(_fresh_settings(), need_llm=False) as services:
        if group:
            r = await services.revocation.remove_group_member("cli", user, group, check_admin=False)
        else:
            assert doc is not None
            doc_id = await _resolve_doc(services, doc)
            r = await services.revocation.revoke_document("cli", user, doc_id, check_admin=False)
    return r.__dict__


@app.command()
def revoke(
    user: str = typer.Option(..., "--user"),
    doc: str = typer.Option(None, "--doc", help="Document UUID or source path, e.g. hr/salary-bands.md"),
    group: str = typer.Option(None, "--group", help="Remove the user from this group instead"),
) -> None:
    """Revoke a user's access to a document (or group membership). Effective on the next query."""
    if bool(doc) == bool(group):
        raise typer.BadParameter("pass exactly one of --doc or --group")
    typer.echo(json.dumps(run(_revoke(user, doc, group)), indent=2))


@overrides_app.command("list")
def overrides_list() -> None:
    """Show active revocation overrides (tuples sync will not re-grant)."""
    from core.services import open_services

    async def go() -> list[str]:
        async with open_services(_fresh_settings(), need_llm=False) as services:
            return sorted(f"{t.user} {t.relation} {t.object}" for t in await services.store.list_overrides())

    for line in run(go()):
        typer.echo(line)


@overrides_app.command("clear")
def overrides_clear(
    user: str = typer.Option(..., "--user"),
    obj: str = typer.Option(..., "--object", help="e.g. document:<uuid> or group:hr"),
) -> None:
    """Drop overrides for one subject/object, so the source's grant applies again at the next sync."""
    from core.services import open_services
    from core.types import user_subject

    async def go() -> int:
        async with open_services(_fresh_settings(), need_llm=False) as services:
            subject = user_subject(user)
            matches = [t for t in await services.store.list_overrides() if t.user == subject and t.object == obj]
            await services.store.remove_overrides(matches)
            await services.revocation.audit("cli", "clear_override", obj, subject)
            return len(matches)

    typer.echo(f"removed {run(go())} override(s); run `nkrag sync` to re-apply the source's grants")


def _csv(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))


def _llm_options(
    settings: Settings,
    *,
    quick: bool,
    sample: int | None,
    personas: str | None,
    arms: str | None,
    no_cache_subset: int | None,
    groundedness: str,
    hhem_dir: Path | None,
    judge: str,
    name: str,
    out_dir: Path,
    cache_dir: Path | None,
    model_digest: str | None,
    num_ctx: int | None,
    kv_cache_type: str | None,
) -> Any:
    """Everything that can be wrong is checked here, before the corpus is ingested or the model is asked anything."""
    from cli import llm_tools
    from eval import harness
    from eval.corpus import spec
    from eval.groundedness import GroundednessUnavailable
    from eval.judge import JUDGES
    from eval.llm_pass import PassConfig

    if settings.llm_provider != "openai_compat":
        raise _fail("--llm-pass needs LLM_PROVIDER=openai_compat (see docs/WINDOWS.md)")
    overrides: dict[str, Any] = {}
    if sample is not None:
        overrides["sample"] = sample
    if no_cache_subset is not None:
        overrides["determinism"] = no_cache_subset
    if personas is not None:
        overrides["personas"] = _csv(personas)
        unknown = set(overrides["personas"]) - set(spec.PERSONAS)
        if unknown or not overrides["personas"]:
            raise _fail(f"--llm-personas must be drawn from: {', '.join(spec.PERSONAS)}")
    if arms is not None:
        overrides["arms"] = _csv(arms)
        if "guess" in overrides["arms"]:
            overrides["guess"] = PassConfig().guess  # --quick makes no guess calls unless the arm is asked for
    try:
        config = PassConfig.quick(**overrides) if quick else PassConfig(**overrides)
        if judge not in JUDGES:
            raise ValueError(f"--judge must be one of: {', '.join(JUDGES)}")
        if not name.rstrip(". ") or any(c in name for c in "/\\:") or name.rstrip(". ").casefold() == "latest":
            raise ValueError("--out-name must be a bare file stem other than 'latest'")
        harness.check_groundedness(groundedness, hhem_dir)
        harness.load_floors()
        harness.unanswerable_dump_path(cache_dir, name)
    except (ValueError, GroundednessUnavailable) as exc:
        raise _fail(str(exc)) from None
    check = run(llm_tools.llm_check(settings))
    for warning in check.warnings:
        typer.echo(f"WARNING: {warning}", err=True)
    if not check.ok:
        raise _fail("\n".join(check.lines))
    try:
        context = run(
            harness.detect_run_context(
                settings, model_digest=model_digest, num_ctx=num_ctx, kv_cache_type=kv_cache_type
            )
        )
    except ValueError as exc:
        raise _fail(str(exc)) from None
    if context.model_digest == "unknown":
        typer.echo(
            "WARNING: model digest unknown, so replies are not cached and a run cannot resume (--model-digest)",
            err=True,
        )
    return harness.LLMPassOptions(
        config=config,
        context=context,
        name=name,
        out_dir=out_dir,
        cache_dir=cache_dir,
        groundedness=groundedness,
        hhem_dir=hhem_dir,
        judge=judge,
    )


_OUT_DIR = typer.Option(None, help="Report directory (default: eval/results)")
_HHEM_DIR = typer.Option(None, help="LLM pass: HHEM model directory (default: NKRAG_HHEM_DIR)")
_CACHE_DIR = typer.Option(None, help="LLM pass: reply cache (default: NKRAG_CACHE_DIR or .cache/eval-llm)")


@app.command("eval")
def eval_(
    side_channel: int = typer.Option(200, help="Queries per arm for the latency side-channel test"),
    postfilter: bool = typer.Option(True, help="Also run the benign set with the post-filter strategy"),
    llm_pass: bool = typer.Option(
        False, "--llm-pass", help="Also measure the local model (LLM_PROVIDER=openai_compat)"
    ),
    out_name: str = typer.Option(
        None, help="Report name. Default: latest; with --llm-pass it names the LLM report (default: llm-pass)"
    ),
    out_dir: Path = _OUT_DIR,
    quick: bool = typer.Option(False, "--quick", help="LLM pass: the small first-run sample"),
    llm_sample: int = typer.Option(None, min=1, help="LLM pass: answerable questions to sample"),
    llm_personas: str = typer.Option(None, help="LLM pass: comma-separated personas"),
    arms: str = typer.Option(None, help="LLM pass: comma-separated, from rag,closed,distract,guess (rag required)"),
    no_cache_subset: int = typer.Option(
        None, min=0, help="LLM pass: questions asked twice with the cache bypassed (determinism, latency)"
    ),
    groundedness: str = typer.Option(None, help="LLM pass: none (default) or hhem"),
    hhem_dir: Path = _HHEM_DIR,
    judge: str = typer.Option(None, help="LLM pass: a judge from eval/judge.py (default: none)"),
    cache_dir: Path = _CACHE_DIR,
    model_digest: str = typer.Option(
        None, help="LLM pass: model digest, only needed when the server has no Ollama /api/tags (the fake server)"
    ),
    num_ctx: int = typer.Option(None, min=1, help="LLM pass: the server's context length, recorded and cache-keyed"),
    kv_cache_type: str = typer.Option(None, help="LLM pass: the server's KV cache type, recorded and cache-keyed"),
) -> None:
    """Run the eval (docs/EVALUATION.md) and write eval/results/latest.md. Exit 1 on any leak or hard failure.

    Uses its own database (nkrag_eval next to DATABASE_URL) and a fresh OpenFGA store; application data is untouched.
    With --llm-pass the stub main report is written as <out-name>-main.md, so latest.md is left alone."""
    from eval import harness

    settings = _fresh_settings()
    out_dir = out_dir or harness.RESULTS
    given = {
        "--quick": quick or None,
        "--llm-sample": llm_sample,
        "--llm-personas": llm_personas,
        "--arms": arms,
        "--no-cache-subset": no_cache_subset,
        "--groundedness": groundedness,
        "--hhem-dir": hhem_dir,
        "--judge": judge,
        "--cache-dir": cache_dir,
        "--model-digest": model_digest,
        "--num-ctx": num_ctx,
        "--kv-cache-type": kv_cache_type,
    }
    options = None
    if llm_pass:
        llm_name = "llm-pass" if out_name is None else out_name
        options = _llm_options(
            settings,
            quick=quick,
            sample=llm_sample,
            personas=llm_personas,
            arms=arms,
            no_cache_subset=no_cache_subset,
            groundedness=groundedness or "none",
            hhem_dir=hhem_dir,
            judge=judge or "none",
            name=llm_name,
            out_dir=out_dir,
            cache_dir=cache_dir,
            model_digest=model_digest,
            num_ctx=num_ctx,
            kv_cache_type=kv_cache_type,
        )
        main_name = f"{llm_name}-main"
    else:
        extra = [flag for flag, value in given.items() if value is not None]
        if extra:
            raise _fail(f"{', '.join(extra)}: only with --llm-pass")
        main_name = "latest" if out_name is None else out_name
        if not main_name or main_name in {".", ".."} or any(c in main_name for c in "/\\:"):
            raise _fail("--out-name must be a bare file stem")

    result = run(harness.run_eval(settings, side_channel_n=side_channel, postfilter=postfilter, llm_pass=options))
    path = harness.write_report(result, out_dir, main_name)
    for m in result.metrics:
        typer.echo(f"{m.status:6} {m.name}: {m.value}")
    typer.echo(f"report: {path}")
    failed = result.failed
    if options is not None and result.llm_pass is not None:
        for row in result.llm_pass["rows"]:
            typer.echo(f"{row['status']:6} {row['name']}: {row['value']}")
            failed = failed or row["status"] == "FAIL"
        typer.echo(f"LLM report: {options.out_dir / f'{options.name}.md'}")
        typer.echo(
            "Unanswerable answers, to read once (M14a): "
            f"{harness.unanswerable_dump_path(options.cache_dir, options.name)}"
        )
    if failed:
        raise typer.Exit(1)


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the API (uvicorn)."""
    import uvicorn

    # Drive the server from our own loop: on Windows uvicorn would otherwise pick Proactor, which
    # psycopg's async mode cannot use.
    config = uvicorn.Config("api.main:app_factory", factory=True, host=host, port=port)
    run(uvicorn.Server(config).serve())


async def _demo(settings: Settings, port: int, open_browser: bool) -> None:
    """Open the sample first, so a failure is one line and not a traceback from the server's startup."""
    import httpx
    import psycopg
    import uvicorn

    from api.companies import LoadFailed
    from api.demo import DemoRefused, create_demo_app
    from core.authz import AuthzUnavailable
    from core.company_stack import CompanyStackError, CompanyStacks
    from core.embedding import build_embedder
    from core.llm import build_llm

    url = f"http://127.0.0.1:{port}/demo"
    started = False
    llm = None
    # The pool logs every failed connection attempt; the one line below says enough.
    logging.getLogger("psycopg.pool").setLevel(logging.ERROR)
    try:
        llm = build_llm(settings)
        embedder = build_embedder(settings)
        app_ = create_demo_app(settings, CompanyStacks(settings, embedder=embedder, llm=llm), llm)
        host = app_.state.host
        try:
            await host.start()
            server = uvicorn.Server(uvicorn.Config(app_, host="127.0.0.1", port=port, log_level="warning"))
            started = True
            serving = asyncio.ensure_future(server.serve())
            while not (server.started or serving.done()):  # noqa: ASYNC110 (uvicorn has no started event)
                await asyncio.sleep(0.05)
            if server.started:
                model = getattr(llm, "model", None)
                provider = str(getattr(llm, "name", "unknown"))
                answers = "stub (quoted passages, no model)" if provider == "stub" else f"{provider} ({model})"
                typer.echo(f"Demo: {url}\nAnswers: {answers}\nPress Ctrl+C to stop.")
                if open_browser:
                    webbrowser.open(url)
            await serving
        finally:
            await host.close()
    except (DemoRefused, LoadFailed, CompanyStackError) as exc:
        raise _fail(str(exc)) from None
    except Exception as exc:
        if started:
            raise
        if not isinstance(exc, (AuthzUnavailable, psycopg.Error, httpx.HTTPError)):
            raise _fail(f"The demo could not start ({type(exc).__name__}).") from None
        raise _fail(
            f"Cannot reach the stack ({type(exc).__name__}). Start it (scripts\\demo.ps1 on Windows), then try again."
        ) from None
    finally:
        aclose = getattr(llm, "aclose", None)
        if aclose is not None:
            await aclose()


def _demo_settings_or_fail() -> Settings:
    """The settings of `demo` and `company`, or a clean exit 1."""
    from api.demo import DemoRefused, demo_settings
    from cli.llm_tools import settings_error_lines

    try:
        settings = demo_settings()
    except DemoRefused as exc:
        raise _fail(str(exc)) from None
    except ValidationError as exc:
        raise _fail("\n".join(settings_error_lines(exc))) from None
    configure_logging(settings.log_level)
    return settings


@app.command()
def demo(
    port: int = typer.Option(8000, min=1, max=65535, help="Port on 127.0.0.1"),
    open_browser: bool = typer.Option(False, "--open", help="Open the page in the default browser"),
) -> None:
    """Serve the local demo page on the sample company and the company folders (127.0.0.1 only)."""
    settings = _demo_settings_or_fail()
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            raise _fail(f"Port {port} is in use; choose another with --port.") from None
    with contextlib.suppress(KeyboardInterrupt):
        run(_demo(settings, port, open_browser))


@company_app.command("list")
def company_list() -> None:
    """The bundled sample, the company folders, and which of them have stored data."""
    from cli.llm_tools import use_utf8_output
    from core.companies import companies_dir, list_companies
    from core.company_stack import CompanyStacks

    use_utf8_output()
    settings = _demo_settings_or_fail()
    stored: set[str] = set()
    try:
        stored = run(CompanyStacks(settings).stored_slugs())
    except Exception as exc:
        typer.echo(f"Stored data is not shown: the database cannot be reached ({type(exc).__name__}).", err=True)
    seen: set[str] = set()
    try:
        companies = list_companies(companies_dir(settings))
    except OSError:
        raise _fail("The companies folder cannot be read.") from None
    for company in companies:
        owner = company.slug not in seen
        seen.add(company.slug)
        line = f"{company.slug or '-'}  {company.name}"
        if owner and company.slug in stored:
            line += "  [stored data]"
        if company.problem:
            line += f"  problem: {company.problem}"
        typer.echo(line)
    for slug in sorted(stored - seen):
        typer.echo(f"{slug}  [stored data, folder gone]")


@company_app.command("check")
def company_check(target: str = typer.Argument(..., help="A company's slug, or a folder")) -> None:
    """Show who would be able to open what, without any database. Exit 1 when there are problems."""
    from cli.llm_tools import use_utf8_output
    from core.companies import Company, check, companies_dir, find_company, list_companies, slugify

    use_utf8_output()
    settings = _demo_settings_or_fail()
    try:
        company = find_company(list_companies(companies_dir(settings)), target)
    except OSError:
        raise _fail("The companies folder cannot be read.") from None
    if company is None:
        folder = Path(target).resolve()
        if not folder.is_dir():
            raise _fail(f"No company or folder is called {target!r}.")
        # Listed from its parent, so company.yaml and name clashes are reported as the page reports them.
        siblings: list[Company] = []
        with contextlib.suppress(OSError):
            siblings = list_companies(folder.parent)
        listed = (c for c in siblings if c.root.resolve() == folder)
        company = next(listed, Company(slugify(folder.name), folder.name, folder))
    report = run(check(company, max_document_bytes=settings.max_document_bytes)).report

    titles = {d.id: d.title for d in report.documents}
    typer.echo(f"{report.name}: {len(report.people)} people, {len(report.documents)} documents")
    for heading, lines in (
        ("Problems", report.problems),
        ("Warnings", report.warnings),
        ("Everyone can open", [titles[d] for d in report.everyone]),
        ("Nobody can open", [titles[d] for d in report.nobody]),
    ):
        if lines:
            typer.echo(f"{heading}:")
            for line in lines:
                typer.echo(f"  {line}")
    if report.people:
        typer.echo("Who can open what:")
    for person in report.people:
        opens = [titles[a.document_id] for a in report.access if a.user_id == person.id]
        notes = ["admin"] if person.admin else []
        notes += person.groups
        label = f"{person.id} ({', '.join(notes)})" if notes else person.id
        typer.echo(f"  {label}: {', '.join(opens) or 'nothing'}")
    if not report.can_load:
        raise typer.Exit(1)


@company_app.command("delete")
def company_delete(
    slug: str = typer.Argument(..., help="The company's slug, as `company list` shows it"),
    yes: bool = typer.Option(False, "--yes", help="Required: delete without asking"),
) -> None:
    """Delete a company's database and OpenFGA store. Its folder is never touched."""
    from core.companies import valid_slug
    from core.company_stack import CompanyStacks

    settings = _demo_settings_or_fail()
    if not valid_slug(slug):
        raise _fail("That is not a company slug (see `nkrag company list`).")
    if not yes:
        raise _fail(f"This deletes the database and the permissions of {slug}; add --yes to do it.")
    stacks = CompanyStacks(settings)
    try:
        stored = slug in run(stacks.stored_slugs())
        run(stacks.delete(slug))
    except Exception as exc:
        raise _fail(
            f"The data could not be deleted ({type(exc).__name__}). Start the stack and run it again."
        ) from None
    typer.echo(f"Deleted the stored data of {slug}." if stored else f"Nothing was stored for {slug}.")


@app.command()
def worker() -> None:
    """Run the arq ingestion worker (on a selector loop, like `serve`)."""
    from arq.worker import create_worker

    from worker.main import WorkerSettings

    async def go() -> None:
        w = create_worker(WorkerSettings)  # type: ignore[arg-type]
        try:
            await w.async_run()
        finally:
            await w.close()

    run(go())


if __name__ == "__main__":
    app()
