"""Migration 0004 and audit v2 against real Postgres (marker: integration).

`alembic upgrade head`, write and read back every new field through `PgStore.insert_audit`, `alembic downgrade 0003`
(old rows survive, new columns are gone), then upgrade again. Uses the same `nkrag_test` database as test_stack and
always leaves it at head. Run: `uv run pytest -m integration tests/integration/test_audit_v2.py`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from uuid import UUID, uuid4

import psycopg
import pytest

from core.config import PROJECT_ROOT
from core.store import AuditEntry
from core.store_pg import PgStore
from tests.integration.test_stack import DATABASE_URL, _prepare_database

pytestmark = pytest.mark.integration

V2_COLUMNS = {"llm_provider", "llm_model", "llm_outcome", "llm_latency_ms", "quarantined", "llm_endpoint_class"}


def _alembic(*args: str) -> None:
    env = {**os.environ, "DATABASE_URL": DATABASE_URL}
    subprocess.run([sys.executable, "-m", "alembic", *args], cwd=PROJECT_ROOT, env=env, check=True)  # noqa: S603  (fixed argv, our own interpreter)


def _columns(conn: psycopg.Connection) -> set[str]:
    rows = conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'query_audit'")
    return {r[0] for r in rows.fetchall()}


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    _prepare_database()  # created and at head
    with psycopg.connect(DATABASE_URL, autocommit=True) as c:
        c.execute("TRUNCATE query_audit")
        try:
            yield c
        finally:
            _alembic("upgrade", "head")  # whatever the test did, leave the shared database migrated


async def test_new_fields_are_written_and_read_back(conn: psycopg.Connection) -> None:
    assert _columns(conn) >= V2_COLUMNS
    store = await PgStore.open(DATABASE_URL)
    docs = (uuid4(), uuid4())
    try:
        await store.insert_audit(
            AuditEntry(
                user_id="iris",
                k=5,
                returned_doc_ids=docs,
                postcheck_dropped=2,
                strategy="prefilter",
                latency_ms=900,
                llm_provider="openai_compat",
                llm_model="qwen3:4b-instruct-2507-q4_K_M",
                llm_outcome="refused",
                llm_latency_ms=845,
                quarantined=1,
                llm_endpoint_class="loopback",
            )
        )
        await store.insert_audit(AuditEntry("sam", 3, (), 0, "postfilter", 5))  # defaults only
    finally:
        await store.close()

    full = conn.execute(
        """SELECT returned_doc_ids, llm_provider, llm_model, llm_outcome, llm_latency_ms, quarantined,
                  llm_endpoint_class FROM query_audit WHERE user_id = 'iris'"""
    ).fetchone()
    assert full == (list(docs), "openai_compat", "qwen3:4b-instruct-2507-q4_K_M", "refused", 845, 1, "loopback")
    bare = conn.execute(
        """SELECT llm_provider, llm_model, llm_outcome, llm_latency_ms, quarantined, llm_endpoint_class
           FROM query_audit WHERE user_id = 'sam'"""
    ).fetchone()
    assert bare == (None, None, None, None, 0, "none")


async def test_downgrade_to_0003_and_reupgrade_round_trip(conn: psycopg.Connection) -> None:
    store = await PgStore.open(DATABASE_URL)
    try:
        await store.insert_audit(AuditEntry("iris", 5, (uuid4(),), 0, "prefilter", 7, llm_provider="stub"))
    finally:
        await store.close()

    _alembic("downgrade", "0003")
    assert _columns(conn).isdisjoint(V2_COLUMNS)
    row = conn.execute("SELECT user_id, k, strategy, latency_ms FROM query_audit").fetchone()
    assert row == ("iris", 5, "prefilter", 7)  # the old columns and rows survive a downgrade
    # a writer from before 0004 (no v2 columns) still works against the downgraded schema
    conn.execute(
        "INSERT INTO query_audit (user_id, k, returned_doc_ids, strategy, latency_ms) "
        "VALUES ('old', 1, %s, 'prefilter', 1)",
        ([UUID(int=1)],),
    )

    _alembic("upgrade", "head")
    assert _columns(conn) >= V2_COLUMNS
    legacy = conn.execute(
        """SELECT llm_provider, llm_model, llm_outcome, llm_latency_ms, quarantined, llm_endpoint_class
           FROM query_audit WHERE user_id = 'old'"""
    ).fetchone()
    assert legacy == (None, None, None, None, 0, "none")  # pre-0004 rows read as unknown, not as a model call
