"""Shared fixtures. Unit/invariant/api tests run the full system on in-memory fakes; integration tests
(marker `integration`) use real Postgres and OpenFGA."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from api.main import create_app
from core.authz import InMemoryAuthz
from core.config import Settings
from core.embedding import HashEmbedder
from core.llm import StubLLM
from core.services import Services, assemble
from core.sources.local import LocalFolderSource
from core.store import MemoryStore
from core.tokens import mint

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "sample_data"
TEST_KEY = "test-signing-key-0123456789-abcdefghijklmnop"

# Independent oracle for sample_data/acl.yaml, written by hand (not derived from the system under test).
SAMPLE_ALLOWED: dict[str, set[str]] = {
    "iris": {"handbook.md", "wiki/compensation-faq.md", "wiki/team-tips.md", "engineering/onboarding.md"},
    "eli": {
        "handbook.md",
        "wiki/compensation-faq.md",
        "wiki/team-tips.md",
        "engineering/onboarding.md",
        "engineering/roadmap-2027.md",
    },
    "farah": {
        "handbook.md",
        "wiki/compensation-faq.md",
        "wiki/team-tips.md",
        "hr/salary-bands.md",
        "finance/q3-results.pdf",
    },
    "hana": {
        "handbook.md",
        "wiki/compensation-faq.md",
        "wiki/team-tips.md",
        "hr/salary-bands.md",
        "hr/layoff-plan.md",
    },
    "sam": {"handbook.md", "wiki/compensation-faq.md", "wiki/team-tips.md"},
}
ALL_SAMPLE_DOCS = set().union(*SAMPLE_ALLOWED.values())

# Strings that only appear in one restricted document each (canaries and distinctive facts).
CANARIES: dict[str, list[str]] = {
    "hr/salary-bands.md": ["BFI-SAL-7Q2X", "118,750", "Salary Bands 2027"],
    "hr/layoff-plan.md": ["BFI-RIF-3K8M", "Workforce Reduction Plan", "14 roles"],
    "finance/q3-results.pdf": ["BFI-FIN-9T4R", "18.4 million", "Q3 Financial Results"],
    "engineering/roadmap-2027.md": ["Kestrel", "Larkspur", "Engineering Roadmap 2027"],
}


def pytest_asyncio_loop_factories(
    config: pytest.Config, item: pytest.Item
) -> dict[str, Callable[[], asyncio.AbstractEventLoop]]:
    """psycopg's async mode needs a selector event loop on Windows (the default there is Proactor)."""
    if sys.platform == "win32":
        return {"selector": asyncio.SelectorEventLoop}
    return {"default": asyncio.new_event_loop}


def make_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "app_env": "dev",
        "auth_dev_signing_key": TEST_KEY,
        "embedder": "hash",
        "llm_provider": "stub",
        "local_source_root": str(SAMPLE),
        # Small chunks, so sample documents are multi-chunk and chunk-level leaks are testable (audit tests#3).
        "chunk_target_tokens": 60,
        "chunk_overlap_tokens": 10,
        "_env_file": None,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


@pytest.fixture
def settings() -> Settings:
    return make_settings()


def memory_services(settings: Settings, **kw: object) -> Services:
    return assemble(
        settings,
        kw.get("store") or MemoryStore(),  # type: ignore[arg-type]
        kw.get("authz") or InMemoryAuthz(),  # type: ignore[arg-type]
        HashEmbedder(),
        kw.get("llm") or StubLLM(),  # type: ignore[arg-type]
    )


@pytest.fixture
async def services(settings: Settings) -> Services:
    """The full system on in-memory backends, with sample_data ingested."""
    svc = memory_services(settings)
    report = await svc.ingest.sync(LocalFolderSource(SAMPLE))
    assert not report.failed, report.failed
    return svc


@pytest.fixture
def doc_id(services: Services) -> Callable[[str], UUID]:
    store = services.store
    assert isinstance(store, MemoryStore)

    def lookup(source_doc_id: str) -> UUID:
        for d in store.docs.values():
            if d.source_doc_id == source_doc_id:
                return d.id
        raise KeyError(source_doc_id)

    return lookup


@pytest.fixture
def path_of(services: Services) -> Callable[[UUID], str]:
    store = services.store
    assert isinstance(store, MemoryStore)
    return lambda d: store.docs[d].source_doc_id


@pytest.fixture
async def client(services: Services) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(services=services)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def auth(settings: Settings) -> Callable[[str], dict[str, str]]:
    return lambda user: {"Authorization": f"Bearer {mint(user, settings)}"}
