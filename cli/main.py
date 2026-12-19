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

from core.config import Settings, get_settings

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Need-to-Know RAG operations")
T = TypeVar("T")

MODEL_JSON = Path(__file__).resolve().parent.parent / "authz" / "model.json"
ENV_LOCAL = Path(".env.local")


@app.callback()
def _root() -> None:
    """Need-to-Know RAG operations."""


def run(coro: Coroutine[Any, Any, T]) -> T:
    """asyncio.run with a selector loop on Windows (psycopg's async mode does not support Proactor)."""
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


def _fresh_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()


@app.command()
def migrate() -> None:
    """Apply database migrations (alembic upgrade head)."""
    raise SystemExit(subprocess.call([sys.executable, "-m", "alembic", "upgrade", "head"]))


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
    async with open_services(settings) as services:
        report = await services.ingest.sync(LocalFolderSource(root))
    return {
        "upserted": len(report.upserted),
        "unchanged": len(report.unchanged),
        "deleted": len(report.deleted),
        "failed": report.failed,
    }


@app.command()
def sync(root: str = typer.Option(None, help="Source root (default: LOCAL_SOURCE_ROOT)")) -> None:
    """Ingest a local folder source inline (no queue)."""
    result = run(_sync(root or get_settings().local_source_root))
    typer.echo(json.dumps(result, indent=2))
    if result["failed"]:
        raise typer.Exit(1)


@app.command()
def seed(root: str = typer.Option("sample_data", help="Source root to ingest")) -> None:
    """Create the OpenFGA store/model if needed, then ingest sample_data/ inline."""
    settings = _fresh_settings()
    if not settings.openfga_store_id or not settings.openfga_authorization_model_id:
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

    async with open_services(_fresh_settings()) as services:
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
    """Run the arq ingestion worker."""
    from arq import run_worker

    from worker.main import WorkerSettings

    run_worker(WorkerSettings)  # type: ignore[arg-type]


if __name__ == "__main__":
    app()
