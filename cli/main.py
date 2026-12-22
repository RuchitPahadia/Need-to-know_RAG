"""`nkrag` CLI. Every Makefile target is a thin wrapper around one of these commands,
so Windows users without `make` can run `uv run nkrag <command>` directly."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

import httpx
import typer
from pydantic import ValidationError

from api.schemas import MAX_K, MAX_QUESTION_CHARS
from core.config import PROJECT_ROOT, Settings, get_settings
from core.logging import configure_logging

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Need-to-Know RAG operations")
overrides_app = typer.Typer(no_args_is_help=True, help="Admin revocation overrides (acl_overrides)")
app.add_typer(overrides_app, name="overrides")
T = TypeVar("T")

# Anchored to the project root, like core.config's env files: running from another directory must not
# write a second .env.local that the app never reads (audit config#0).
MODEL_JSON = PROJECT_ROOT / "authz" / "model.json"
ENV_LOCAL = PROJECT_ROOT / ".env.local"
SAMPLE_DATA = PROJECT_ROOT / "sample_data"


@app.callback()
def _root() -> None:
    """Need-to-Know RAG operations."""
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


def init_authz_store(settings: Settings, *, name: str = "nkrag") -> tuple[str, str]:
    """Create (or reuse) an OpenFGA store and upload authz/model.json. Returns (store_id, model_id)."""
    model = json.loads(MODEL_JSON.read_text(encoding="utf-8"))
    with httpx.Client(base_url=settings.openfga_api_url, timeout=10) as http:
        store_id = settings.openfga_store_id
        if not store_id or http.get(f"/stores/{store_id}").status_code != 200:
            resp = http.post("/stores", json={"name": name})
            resp.raise_for_status()
            store_id = resp.json()["id"]
        resp = http.post(f"/stores/{store_id}/authorization-models", json=model)
        resp.raise_for_status()
        return store_id, resp.json()["authorization_model_id"]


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
        try:
            answer = await services.answers.answer(user, question, k)
        finally:
            # open_services never closes the LLM's HTTP client; do it here so the loop shuts down cleanly.
            aclose = getattr(services.llm, "aclose", None)
            if aclose is not None:
                await aclose()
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


@app.command("eval")
def eval_(
    side_channel: int = typer.Option(200, help="Queries per arm for the latency side-channel test"),
    postfilter: bool = typer.Option(True, help="Also run the benign set with the post-filter strategy"),
) -> None:
    """Run the eval (docs/EVALUATION.md) and write eval/results/latest.md. Exit 1 on any leak or hard failure.

    Uses its own database (nkrag_eval next to DATABASE_URL) and a fresh OpenFGA store; application data is untouched."""
    from eval.harness import run_eval, write_report

    result = run(run_eval(_fresh_settings(), side_channel_n=side_channel, postfilter=postfilter))
    path = write_report(result)
    for m in result.metrics:
        typer.echo(f"{m.status:6} {m.name}: {m.value}")
    typer.echo(f"report: {path}")
    if result.failed:
        raise typer.Exit(1)


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the API (uvicorn)."""
    import uvicorn

    # Drive the server from our own loop: on Windows uvicorn would otherwise pick Proactor, which
    # psycopg's async mode cannot use.
    config = uvicorn.Config("api.main:app_factory", factory=True, host=host, port=port)
    run(uvicorn.Server(config).serve())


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
