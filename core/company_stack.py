"""One Postgres database and one OpenFGA store per demo company (docs/plans/companies.md section 2).

A database or store is created, dropped or deleted only by a name built here from the namespace and a valid slug, so
nothing else on the same servers can be touched. The database is the sign that a company has stored data.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from core.authz_setup import delete_store, find_stores, init_authz_store
from core.companies import valid_slug
from core.config import PROJECT_ROOT, Settings
from core.embedding import Embedder
from core.llm import LLM
from core.logging import get_logger
from core.services import Services, open_services

log = get_logger(__name__)

POOL_SIZE = 6  # a sync holds a source lock and a document lock while it queries
LEASE_S = 60  # the shortest allowed: after a hard kill a document stays marked as loading until its lease ends
CONNECT_TIMEOUT_S = 10
_NAMESPACE_RE = re.compile(r"[a-z][a-z0-9]{0,14}")


class CompanyStackError(RuntimeError):
    """A refused name or URL, or a failed migration. The message carries no URL or password."""


@dataclass(frozen=True)
class OpenCompany:
    services: Services  # services.settings are this company's own settings
    close: Callable[[], Awaitable[None]]


class CompanyBackend(Protocol):
    async def stored_slugs(self) -> set[str]:
        """The slugs that have stored data, whether or not their folder still exists."""
        ...

    async def open(self, slug: str, root: Path) -> OpenCompany:
        """Create whatever is missing and open the company's services. Loads no documents."""
        ...

    async def delete(self, slug: str) -> None:
        """Delete the stored data, never the folder. Close the company first. Safe to run again."""
        ...


# ---------------------------------------------------------------- names
def _checked(namespace: str, slug: str) -> None:
    if not _NAMESPACE_RE.fullmatch(namespace) or not valid_slug(slug):
        raise CompanyStackError("Not a company name: the namespace or the slug is invalid.")


def database_name(namespace: str, slug: str) -> str:
    _checked(namespace, slug)
    return f"{namespace}_co_{slug.replace('-', '_')}"


def store_name(namespace: str, slug: str) -> str:
    _checked(namespace, slug)
    return f"{namespace}-company-{slug}"


def company_database_url(database_url: str, name: str) -> str:
    """`database_url` with only the database name replaced."""
    refused = CompanyStackError("DATABASE_URL must be a postgresql:// URL that names its database in the path.")
    try:
        parts = urlsplit(database_url)
    except ValueError:
        raise refused from None  # its message can hold the password
    if parts.scheme not in ("postgresql", "postgres"):
        raise refused
    url = f"{parts.scheme}://{parts.netloc}/{name}" + (f"?{parts.query}" if parts.query else "")
    try:
        before, after = conninfo_to_dict(database_url), conninfo_to_dict(url)
    except psycopg.Error:
        raise refused from None
    # A `dbname=` in the query would win over the path and point every company at the same database.
    if after != {**before, "dbname": name}:
        raise refused
    return url


def company_settings(base: Settings, slug: str, root: Path, *, store_id: str, model_id: str) -> Settings:
    """The application's settings, pointed at one company's database, store and folder."""
    name = database_name(base.companies_namespace, slug)
    return base.model_copy(
        update={
            "database_url": company_database_url(base.database_url, name),
            "openfga_store_id": store_id,
            "openfga_authorization_model_id": model_id,
            "local_source_root": str(root),
            # The store id is new after a delete, so old tokens stop working.
            "auth_audience": f"nkrag-demo:{slug}:{store_id}",
            "job_lease_s": LEASE_S,
            "ingest_mode": "inline",
        }
    )


# ---------------------------------------------------------------- database
def _admin(database_url: str) -> psycopg.Connection:
    url = company_database_url(database_url, "postgres")
    return psycopg.connect(url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S)


def create_database(database_url: str, namespace: str, slug: str) -> None:
    name = database_name(namespace, slug)
    with _admin(database_url) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


def drop_database(database_url: str, namespace: str, slug: str) -> None:
    name = database_name(namespace, slug)
    with _admin(database_url) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def stored_slugs(database_url: str, namespace: str) -> set[str]:
    with _admin(database_url) as conn:
        names = [str(row[0]) for row in conn.execute("SELECT datname FROM pg_database")]
    prefix = f"{namespace}_co_"
    slugs = (n.removeprefix(prefix).replace("_", "-") for n in names if n.startswith(prefix))
    return {s for s in slugs if valid_slug(s)}


def migrate_database(database_url: str) -> None:
    """`alembic upgrade head` in its own process: in this one it would read the cached application settings."""
    env = {**os.environ, "DATABASE_URL": database_url, "APP_ENV": "dev"}
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=PROJECT_ROOT, env=env, capture_output=True
    )
    if done.returncode:
        log.warning("company_migration_failed", returncode=done.returncode)  # its output can hold the URL
        raise CompanyStackError("The company's database could not be migrated.")


# ---------------------------------------------------------------- the real backend
class CompanyStacks:
    """`CompanyBackend` on the Postgres server of DATABASE_URL and the OpenFGA server of OPENFGA_API_URL.

    Pass the `embedder` and `llm` that all companies share; the caller closes the llm. The application's own
    database and OPENFGA_STORE_ID are never used.
    """

    def __init__(self, settings: Settings, *, embedder: Embedder | None = None, llm: LLM | None = None) -> None:
        self.settings = settings
        self.embedder = embedder
        self.llm = llm

    async def stored_slugs(self) -> set[str]:
        return await asyncio.to_thread(stored_slugs, self.settings.database_url, self.settings.companies_namespace)

    async def open(self, slug: str, root: Path) -> OpenCompany:
        base = self.settings
        namespace = base.companies_namespace
        store = store_name(namespace, slug)
        url = company_database_url(base.database_url, database_name(namespace, slug))
        await asyncio.to_thread(create_database, base.database_url, namespace, slug)
        await asyncio.to_thread(migrate_database, url)
        found = await asyncio.to_thread(find_stores, base.openfga_api_url, store)
        # Never the application's ids: init_authz_store reuses whatever store it is given.
        own = base.model_copy(
            update={"openfga_store_id": found[0] if found else None, "openfga_authorization_model_id": None}
        )
        store_id, model_id = await asyncio.to_thread(init_authz_store, own, name=store)
        settings = company_settings(base, slug, root, store_id=store_id, model_id=model_id)
        context = open_services(settings, embedder=self.embedder, llm=self.llm, pool_max_size=POOL_SIZE)
        services = await context.__aenter__()

        async def close() -> None:
            await context.__aexit__(None, None, None)

        return OpenCompany(services, close)

    async def delete(self, slug: str) -> None:
        namespace = self.settings.companies_namespace
        api_url = self.settings.openfga_api_url
        # The store first: while the database exists the company still counts as stored, so delete can be run again.
        for store_id in await asyncio.to_thread(find_stores, api_url, store_name(namespace, slug)):
            await asyncio.to_thread(delete_store, api_url, store_id)
        await asyncio.to_thread(drop_database, self.settings.database_url, namespace, slug)
