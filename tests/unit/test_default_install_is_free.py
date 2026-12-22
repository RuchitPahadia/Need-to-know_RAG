"""A default install is free, offline and Claude-less: stub LLM, no SDK imported, no outbound network in tests."""

from __future__ import annotations

import socket
import subprocess
import sys

import pytest

from core.config import Settings
from core.llm import StubLLM, build_llm
from tests.conftest import ROOT, NetworkBlockedError, is_loopback_host, make_settings

# A TEST-NET-3 address (RFC 5737): never routable, so nothing can listen there even if the guard failed.
BLOCKED_IP = "203.0.113.1"


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


def test_default_provider_is_stub(clean_env: None) -> None:
    assert Settings(_env_file=None).llm_provider == "stub"


def test_build_llm_default_is_stub() -> None:
    assert isinstance(build_llm(make_settings()), StubLLM)


def test_importing_core_llm_does_not_import_anthropic() -> None:
    # A subprocess, because other tests in this process may already have imported or faked the SDK.
    code = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); import core.llm; "
        "sys.exit(1 if 'anthropic' in sys.modules else 0)"
    )
    result = subprocess.run([sys.executable, "-I", "-c", code], check=False, capture_output=True)  # noqa: S603
    assert result.returncode == 0, result.stderr.decode(errors="replace")


@pytest.mark.parametrize(
    "host",
    ["localhost", "LOCALHOST", "127.0.0.1", "127.9.9.9", "::1", "::ffff:127.0.0.1", b"127.0.0.1"],
)
def test_loopback_hosts_allowed(host: object) -> None:
    assert is_loopback_host(host)


@pytest.mark.parametrize("host", [BLOCKED_IP, "example.com", "0.0.0.0", "::ffff:10.0.0.1", "2001:db8::1", "", None, 5])  # noqa: S104
def test_non_loopback_hosts_rejected(host: object) -> None:
    assert not is_loopback_host(host)


def test_guard_blocks_connect() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s, pytest.raises(NetworkBlockedError):
        s.connect((BLOCKED_IP, 80))


def test_guard_blocks_connect_ex() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s, pytest.raises(NetworkBlockedError):
        s.connect_ex((BLOCKED_IP, 80))


def test_guard_blocks_sendto() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        with pytest.raises(NetworkBlockedError):
            s.sendto(b"x", (BLOCKED_IP, 9))
        with pytest.raises(NetworkBlockedError):
            s.sendto(b"x", 0, (BLOCKED_IP, 9))


def test_guard_blocks_dns() -> None:
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("example.com", 443)
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo(BLOCKED_IP, 443)


def test_guard_allows_loopback_connect() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            client.connect(("127.0.0.1", port))
            conn, _ = server.accept()
            with conn:
                client.sendall(b"ping")
                assert conn.recv(4) == b"ping"
    assert socket.getaddrinfo("localhost", 80)
