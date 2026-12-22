"""LLM settings: defaults, bounds, and the egress rule (plan D8) that keeps chunks on this machine."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from core.config import Settings, check_llm_endpoint
from core.llm_local import security_warnings
from tests.conftest import make_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


def s(**kw: object) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[arg-type]


def test_defaults() -> None:
    st = s()
    assert st.llm_provider == "stub"
    assert st.llm_base_url == "http://127.0.0.1:11434/v1"
    assert st.llm_model == "qwen3:4b-instruct-2507-q4_K_M"
    assert st.llm_api_key is None
    assert (st.llm_timeout_s, st.llm_max_tokens, st.llm_temperature, st.llm_seed) == (60, 400, 0, 0)
    assert st.llm_json_mode == "json_schema"
    assert st.llm_send_reasoning_effort is True
    assert st.llm_max_sources is None
    assert (st.llm_chunk_char_limit, st.llm_context_tokens) == (1800, 4096)
    assert st.llm_require_citations is False
    assert st.llm_mark_flagged is True
    assert (st.llm_max_concurrency, st.llm_queue_timeout_s) == (1, 10)
    assert st.llm_allow_remote is False
    assert st.injection_quarantine is False  # untouched (D12)


def test_make_settings_still_stub() -> None:
    assert make_settings().llm_provider == "stub"


def test_gemini_is_not_a_provider() -> None:
    with pytest.raises(ValidationError):
        s(llm_provider="gemini")


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("llm_timeout_s", 0),
        ("llm_timeout_s", 601),
        ("llm_max_tokens", 15),
        ("llm_max_tokens", 4097),
        ("llm_temperature", -0.1),
        ("llm_temperature", 1.1),
        ("llm_json_mode", "yaml"),
        ("llm_max_concurrency", 0),
        ("llm_queue_timeout_s", 0),
        ("llm_max_sources", 0),
    ],
)
def test_bounds(field: str, bad: object) -> None:
    with pytest.raises(ValidationError):
        s(**{field: bad})


@pytest.mark.parametrize(("field", "ok"), [("llm_timeout_s", 1), ("llm_timeout_s", 600), ("llm_max_tokens", 16)])
def test_bounds_edges_accepted(field: str, ok: object) -> None:
    assert getattr(s(**{field: ok}), field) == ok


ACCEPT = [
    "http://127.0.0.1:11434/v1",
    "http://localhost:11434/v1",
    "http://[::1]:11434/v1",
    "http://LOCALHOST.:11434/v1",
    "http://127.0.0.1:8080",
    "https://127.0.0.1/v1",
]


@pytest.mark.parametrize("url", ACCEPT)
def test_loopback_urls_accepted(url: str) -> None:
    assert s(llm_base_url=url).llm_base_url == url
    assert check_llm_endpoint(url, model="m") == "loopback"


REJECT = [
    "http://example.com/v1",
    "http://localhost.evil.com/v1",
    "http://127.0.0.1.nip.io:11434/v1",
    "http://evil.com#@127.0.0.1",
    "http://127.0.0.1#@evil.com",
    "http://127.0.0.1@evil.com/v1",
    "http://127.0.0.1\\@evil.com/v1",
    "http://evil.com\\@127.0.0.1/v1",
    "http://user:pw@127.0.0.1:11434/v1",
    "https://generativelanguage.googleapis.com/v1beta/openai",
    "https://generativelanguage.googleapis.com./v1beta/openai",
    "http://[::ffff:127.0.0.1]:11434/v1",
    "http://0.0.0.0:11434/v1",
    "http://127.1:11434/v1",
    "http://127.0.0.1:11434/v1\n",
    "http://127.0.0.1 :11434/v1",
    "http://127.0.0.1\t.evil.com/v1",
    "http://127.0.0.1\x00@evil.com/v1",
    "http://127.0.0.1:11434/v1?x=1",
    "ftp://127.0.0.1/v1",
    "127.0.0.1:11434/v1",
    "file:///etc/passwd",
    "",
]


@pytest.mark.parametrize("url", REJECT)
def test_non_loopback_urls_rejected(url: str) -> None:
    with pytest.raises(ValidationError):
        s(llm_base_url=url)
    with pytest.raises(ValueError):  # noqa: PT011
        check_llm_endpoint(url, model="m")


def test_remote_needs_the_flag_and_is_classified() -> None:
    url = "https://llm.example.com/v1"
    with pytest.raises(ValidationError):
        s(llm_base_url=url)
    st = s(llm_base_url=url, llm_allow_remote=True)
    assert check_llm_endpoint(st.llm_base_url, model="m", allow_remote=True) == "remote"


@pytest.mark.parametrize(
    "url",
    [
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "https://generativelanguage.googleapis.com./v1beta/openai",
        "https://GenerativeLanguage.GoogleAPIs.com/v1",
        "https://googleapis.com/v1",
    ],
)
def test_googleapis_is_refused_even_with_the_flag(url: str) -> None:
    with pytest.raises(ValidationError):
        s(llm_base_url=url, llm_allow_remote=True)


def test_lookalike_of_googleapis_is_just_a_remote_host() -> None:
    assert s(llm_base_url="https://notgoogleapis.com/v1", llm_allow_remote=True).llm_allow_remote


def test_api_key_with_remote_host_needs_the_flag() -> None:
    with pytest.raises(ValidationError):
        s(llm_base_url="https://llm.example.com/v1", llm_api_key="sk-secret-value")
    assert s(llm_base_url="http://127.0.0.1:8080/v1", llm_api_key="sk-secret-value").llm_api_key is not None


def test_cloud_model_tags_need_the_flag() -> None:
    with pytest.raises(ValidationError):
        s(llm_model="foo-cloud")
    with pytest.raises(ValidationError):
        s(llm_model="gpt-oss:120B-CLOUD")
    assert s(llm_model="foo-cloud", llm_allow_remote=True).llm_model == "foo-cloud"


def test_validation_errors_never_echo_the_url_or_key() -> None:
    with pytest.raises(ValidationError) as exc:
        s(llm_base_url="http://user:hunter2-secret@evil.example/v1", llm_api_key="sk-very-secret")
    text = str(exc.value)
    assert "hunter2-secret" not in text
    assert "evil.example" not in text
    assert "sk-very-secret" not in text


def test_idna_failures_never_echo_the_hostname() -> None:
    # httpx decodes the host lazily; the IDNA error message embeds the offending label.
    host = "xn--localhost-9m2e.com"
    with pytest.raises(ValueError, match="not a valid URL") as exc:
        check_llm_endpoint(f"http://{host}", model="m")
    assert str(exc.value) == "LLM_BASE_URL is not a valid URL"
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__
    with pytest.raises(ValidationError) as verr:
        s(llm_base_url=f"http://{host}")
    assert host not in str(verr.value)
    assert "localhost" not in str(verr.value)


def test_env_local_in_project_root_is_ignored_without_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env.local").write_text("LLM_PROVIDER=openai_compat\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert Settings(_env_file=None).llm_provider == "stub"
    # control: the file really would have been read, so the assertion above is not vacuous
    assert Settings(_env_file=str(tmp_path / ".env.local")).llm_provider == "openai_compat"


def test_env_var_selects_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai_compat")
    monkeypatch.setenv("LLM_MAX_SOURCES", "3")
    st = Settings(_env_file=None)
    assert (st.llm_provider, st.llm_max_sources) == ("openai_compat", 3)


# ------------------------------------------------------------------ security_warnings


def test_security_warnings_quiet_for_stub() -> None:
    assert security_warnings(s()) == []


def test_security_warnings_for_local_model_without_quarantine() -> None:
    out = security_warnings(s(llm_provider="openai_compat"))
    assert len(out) == 1
    assert "QUARANTINE" in out[0]
    assert security_warnings(s(llm_provider="openai_compat", injection_quarantine=True)) == []


def test_security_warnings_remote_and_model_tags() -> None:
    st = s(
        llm_provider="openai_compat",
        injection_quarantine=True,
        llm_allow_remote=True,
        llm_base_url="https://llm.example.com/v1",
        llm_model="foo-cloud",
    )
    out = security_warnings(st)
    assert any("LLM_ALLOW_REMOTE" in w for w in out)
    assert any("cloud" in w for w in out)
    assert not any("llm.example.com" in w for w in out)  # the URL is never echoed
    assert any("thinking" in w for w in security_warnings(s(llm_provider="openai_compat", llm_model="qwen3:4b")))
    assert any("thinking" in w for w in security_warnings(s(llm_provider="openai_compat", llm_model="x-thinking-q4")))


def test_security_warnings_claude_is_remote() -> None:
    assert any("third party" in w for w in security_warnings(s(llm_provider="claude")))
