"""Shared fixtures. Unit/invariant/api tests run the full system on in-memory fakes; integration tests
(marker `integration`) use real Postgres and OpenFGA."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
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


# ---------------------------------------------------------------- offline guard
# The default suite must never reach a non-loopback host (no LLM, no model download, no telemetry). Tests that
# legitimately need a server carry one of these markers and are excluded from the default run anyway.
NETWORK_MARKERS = ("integration", "local_model", "hhem_model")


class NetworkBlockedError(RuntimeError):
    """Raised by the autouse guard when a test tries to reach a non-loopback host."""


def is_loopback_host(host: object) -> bool:
    """True for `localhost` and any literal loopback address (127.0.0.0/8, ::1, v4-mapped ::ffff:127.x)."""
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    name = host.strip().rstrip(".").lower()
    if name == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(name.split("%", 1)[0])  # drop an IPv6 scope id such as fe80::1%eth0
    except ValueError:
        return False  # a name that would need DNS
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def _check_address(sock: socket.socket, address: object, op: str) -> None:
    af_unix = getattr(socket, "AF_UNIX", None)  # does not exist on Windows
    if af_unix is not None and sock.family == af_unix:
        return
    host = address[0] if isinstance(address, tuple) and address else address
    if not is_loopback_host(host):
        raise NetworkBlockedError(f"network guard: {op} to non-loopback address {address!r} blocked in tests")


@pytest.fixture(autouse=True)
def _block_external_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if any(request.node.get_closest_marker(m) for m in NETWORK_MARKERS):
        return
    real_connect: Any = socket.socket.connect
    real_connect_ex: Any = socket.socket.connect_ex
    real_sendto: Any = socket.socket.sendto
    real_getaddrinfo: Any = socket.getaddrinfo

    def connect(self: socket.socket, address: Any, /) -> None:
        _check_address(self, address, "connect")
        real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any, /) -> int:
        _check_address(self, address, "connect_ex")
        return int(real_connect_ex(self, address))

    def sendto(self: socket.socket, data: Any, *args: Any) -> int:
        # sendto(data, address) or sendto(data, flags, address): the address is always the last argument.
        if args:
            _check_address(self, args[-1], "sendto")
        return int(real_sendto(self, data, *args))

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in (None, "", b"") and not is_loopback_host(host):
            raise NetworkBlockedError(f"network guard: DNS lookup of {host!r} blocked in tests")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
