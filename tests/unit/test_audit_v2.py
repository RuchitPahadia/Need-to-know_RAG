"""Audit v2 (plan D18): the new AuditEntry fields round-trip through MemoryStore, the migration adds exactly those
columns, QueryResponse did not grow, and the startup LLM check never blocks. A unit test cannot run a migration
against Postgres: tests/integration/test_audit_v2.py does that."""

from __future__ import annotations

import dataclasses
import inspect
import io
import os
import re
from uuid import uuid4

import pytest
import structlog
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from api.main import _log_llm_startup
from api.schemas import CitationOut, QueryResponse
from core.llm_local import LLMCheck
from core.services import Services
from core.store import AuditEntry, MemoryStore
from core.store_pg import PgStore
from tests.conftest import ROOT, make_settings

BASE_FIELDS = {"user_id", "k", "returned_doc_ids", "postcheck_dropped", "strategy", "latency_ms"}
V2_FIELDS = {
    "llm_provider",
    "llm_model",
    "llm_outcome",
    "llm_latency_ms",
    "quarantined",
    "llm_endpoint_class",
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


def _entry(**kw: object) -> AuditEntry:
    base: dict[str, object] = {
        "user_id": "iris",
        "k": 5,
        "returned_doc_ids": (uuid4(),),
        "postcheck_dropped": 1,
        "strategy": "prefilter",
        "latency_ms": 12,
    }
    base.update(kw)
    return AuditEntry(**base)  # type: ignore[arg-type]


async def test_v2_fields_round_trip_through_memory_store() -> None:
    entry = _entry(
        llm_provider="openai_compat",
        llm_model="qwen3:4b-instruct-2507-q4_K_M",
        llm_outcome="refused",
        llm_latency_ms=845,
        quarantined=2,
        llm_endpoint_class="loopback",
    )
    store = MemoryStore()
    await store.insert_audit(entry)
    assert store.audit == [entry]
    got = store.audit[0]
    assert (got.llm_provider, got.llm_model, got.llm_outcome) == ("openai_compat", entry.llm_model, "refused")
    assert (got.llm_latency_ms, got.quarantined, got.llm_endpoint_class) == (845, 2, "loopback")


def test_old_six_argument_construction_still_works_and_defaults_are_inert() -> None:
    entry = AuditEntry("iris", 5, (), 0, "prefilter", 3)
    assert (entry.llm_provider, entry.llm_model, entry.llm_outcome, entry.llm_latency_ms) == (None,) * 4
    assert (entry.quarantined, entry.llm_endpoint_class) == (0, "none")


def test_audit_entry_has_exactly_the_documented_fields() -> None:
    assert {f.name for f in dataclasses.fields(AuditEntry)} == BASE_FIELDS | V2_FIELDS


def test_query_response_is_unchanged() -> None:
    # T3/T6: nothing about the model call (outcome, refusal, quarantine) is visible to the client.
    assert list(QueryResponse.model_fields) == ["query_id", "answer", "citations", "strategy"]
    assert list(CitationOut.model_fields) == [
        "handle",
        "document_id",
        "title",
        "chunk_ordinal",
        "page",
        "snippet",
        "score",
        "injection_flag",
    ]


@pytest.fixture
def hermetic_alembic(monkeypatch: pytest.MonkeyPatch) -> None:
    """migrations/env.py calls core.config.get_settings(), which would read a developer's .env.local: pin it."""
    pinned = make_settings(database_url="postgresql://u:p@127.0.0.1:1/none")
    monkeypatch.setattr("core.config.get_settings", lambda: pinned)


def _migration_sql(direction: str, span: str) -> str:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    buffer = io.StringIO()
    cfg.output_buffer = buffer
    (command.upgrade if direction == "up" else command.downgrade)(cfg, span, sql=True)
    return buffer.getvalue()


@pytest.mark.usefixtures("hermetic_alembic")
def test_migration_0004_is_the_head_and_adds_then_drops_exactly_the_v2_columns() -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["0004"]
    up = _migration_sql("up", "0003:0004")
    down = _migration_sql("down", "0004:0003")
    assert set(re.findall(r"ADD COLUMN (\w+)", up)) == V2_FIELDS
    assert set(re.findall(r"DROP COLUMN (\w+)", down)) == V2_FIELDS
    # defaulted or nullable: existing rows and old writers keep working
    for line in up.splitlines():
        if "ADD COLUMN" in line and "NOT NULL" in line:
            assert "DEFAULT" in line


def test_pg_store_inserts_every_audit_field() -> None:
    source = inspect.getsource(PgStore.insert_audit)
    for name in BASE_FIELDS | V2_FIELDS:
        if name == "k":
            continue  # a one-letter name; covered by the positional parameter count below
        assert re.search(rf"\b{name}\b", source), name
    placeholders = re.search(r"VALUES \(([^)]*)\)", source)
    assert placeholders is not None
    assert placeholders.group(1).count("%s") == len(BASE_FIELDS | V2_FIELDS)


# ------------------------------------------------------------------ startup check never blocks


class _FakeLLM:
    name = "fake"

    def __init__(self, result: LLMCheck | Exception | None) -> None:
        self.result = result
        if result is not None:
            self.check = self._check

    async def _check(self) -> LLMCheck:
        assert self.result is not None
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _services(llm: object, **settings: object) -> Services:
    return Services(  # only settings and llm are read by the startup check
        settings=make_settings(**settings),
        store=None,  # type: ignore[arg-type]
        authz=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
        retriever=None,  # type: ignore[arg-type]
        answers=None,  # type: ignore[arg-type]
        ingest=None,  # type: ignore[arg-type]
        revocation=None,  # type: ignore[arg-type]
    )


async def test_startup_logs_security_warnings_and_the_check_result() -> None:
    llm = _FakeLLM(LLMCheck("m", ("m",), True, ("the model tag looks odd",)))
    services = _services(llm, llm_provider="openai_compat")  # quarantine off with a real LLM: one warning
    with structlog.testing.capture_logs() as logs:
        await _log_llm_startup(services)
    events = [e["event"] for e in logs]
    assert "llm_security_warning" in events
    assert "llm_check" in events
    assert "llm_check_warning" in events


async def test_startup_check_failure_is_a_warning_not_an_exception() -> None:
    services = _services(_FakeLLM(RuntimeError("SECRET-BODY")), llm_provider="openai_compat")
    with structlog.testing.capture_logs() as logs:
        await _log_llm_startup(services)  # must not raise
    failed = [e for e in logs if e["event"] == "llm_startup_check_failed"]
    assert failed
    assert failed[0]["error"] == "RuntimeError"
    assert "SECRET-BODY" not in repr(logs)


async def test_startup_without_a_check_method_is_silent_for_the_stub() -> None:
    with structlog.testing.capture_logs() as logs:
        await _log_llm_startup(_services(_FakeLLM(None)))
    assert logs == []
