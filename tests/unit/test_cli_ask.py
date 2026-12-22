"""`nkrag ask`: the full pipeline from the command line, on in-memory backends (plan P1-C).

`open_services` is replaced by a fake that builds the real `assemble(...)` wiring (the same constructor arguments as
production) and ingests the sample data inside the CLI's own event loop. The local provider is driven through the
recording fake server over `httpx.ASGITransport`: no sockets."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import httpx
import pytest
import typer.main
from pydantic import SecretStr
from typer.testing import CliRunner

import cli.main as cli_main
from cli.llm_tools import AskedCitation, clean_text, format_answer
from core.answer import NO_ACCESS_MESSAGE
from core.config import Settings
from core.llm import LLM, DraftAnswer, LLMUnavailable, SourceChunk, build_llm
from core.llm_local import OpenAICompatLLM
from core.services import Services
from core.sources.local import LocalFolderSource
from eval.fake_llm_server import create_app as create_fake_llm
from tests.conftest import SAMPLE, make_settings, memory_services

QUESTION = "How many vacation days do I get? ZQX-QUESTION-MARKER"
runner = CliRunner()
Opener = Callable[..., AbstractAsyncContextManager[Services]]


@pytest.fixture(autouse=True)
def cli_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The root callback reads settings and reconfigures logging globally: pin both."""
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(cli_main, "configure_logging", lambda *_a, **_k: None)
    use_settings(monkeypatch, cli_settings())


def cli_settings(**kw: object) -> Settings:
    kw.setdefault("openfga_store_id", "store")
    kw.setdefault("openfga_authorization_model_id", "model")
    return make_settings(**kw)


def use_settings(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(cli_main, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_main, "_fresh_settings", lambda: settings)


def patch_services(
    monkeypatch: pytest.MonkeyPatch, make_llm: Callable[[Settings], LLM] = build_llm
) -> list[dict[str, object]]:
    """Replace core.services.open_services; returns a log of (need_llm) calls."""
    calls: list[dict[str, object]] = []

    @asynccontextmanager
    async def opener(settings: Settings, *, need_llm: bool = True) -> AsyncIterator[Services]:
        calls.append({"need_llm": need_llm})
        services = memory_services(settings, llm=make_llm(settings))
        report = await services.ingest.sync(LocalFolderSource(SAMPLE))
        assert not report.failed
        try:
            yield services
        finally:  # as the real open_services does
            aclose = getattr(services.llm, "aclose", None)
            if aclose is not None:
                await aclose()

    monkeypatch.setattr("core.services.open_services", opener)
    return calls


def ask(*args: str, user: str | None = "iris", question: str = QUESTION) -> Any:
    argv = ["ask", question, *(["--user", user] if user else []), *args]
    return runner.invoke(cli_main.app, argv)


def fake_server_llm(mode: str, *, fail: bool = False) -> Callable[[Settings], LLM]:
    def make(settings: Settings) -> LLM:
        if fail:

            def refuse_connection(request: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("boom")

            return OpenAICompatLLM(settings, transport=httpx.MockTransport(refuse_connection))
        return OpenAICompatLLM(settings, transport=httpx.ASGITransport(app=create_fake_llm(mode)))

    return make


# ------------------------------------------------------------------ happy paths


def test_ask_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    utf8: list[bool] = []
    monkeypatch.setattr("cli.llm_tools.use_utf8_output", lambda: utf8.append(True))
    calls = patch_services(monkeypatch)
    result = ask()
    assert result.exit_code == 0, result.output
    assert calls == [{"need_llm": True}]
    assert utf8 == [True]
    assert "Answer:" in result.stdout
    assert "Sources:" in result.stdout
    assert "[S1]" in result.stdout
    assert "Provider: stub" in result.stdout
    assert "latency:" in result.stdout
    assert " ms" in result.stdout
    assert "LLM_PROVIDER=stub" in result.stderr  # the demo hint


def test_ask_local_provider_cites_a_source(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(monkeypatch, cli_settings(llm_provider="openai_compat", injection_quarantine=True))
    patch_services(monkeypatch, fake_server_llm("extractive-good"))
    result = ask("--k", "3")
    assert result.exit_code == 0, result.output
    assert "Provider: openai_compat (qwen3:4b-instruct-2507-q4_K_M)" in result.stdout
    assert "(chunk " in result.stdout  # a citation line with title and ordinal
    assert "Sources: none cited" not in result.stdout
    assert result.stderr == ""  # quarantine on, loopback endpoint: nothing to warn about


def test_ask_refusal_prints_the_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(monkeypatch, cli_settings(llm_provider="openai_compat", injection_quarantine=True))
    patch_services(monkeypatch, fake_server_llm("refuse-all"))
    result = ask()
    assert result.exit_code == 0, result.output
    assert NO_ACCESS_MESSAGE in result.stdout
    assert "Sources: none cited" in result.stdout


def test_ask_prints_security_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(monkeypatch, cli_settings(llm_provider="openai_compat"))  # quarantine off by default
    patch_services(monkeypatch, fake_server_llm("extractive-good"))
    result = ask()
    assert result.exit_code == 0, result.output
    assert "WARNING: a real LLM is configured with INJECTION_QUARANTINE off" in result.stderr


def test_ask_remote_endpoint_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = cli_settings(
        llm_provider="openai_compat", llm_base_url="https://llm.example.com/v1", llm_allow_remote=True
    )
    use_settings(monkeypatch, settings)
    patch_services(monkeypatch, fake_server_llm("extractive-good"))
    result = ask()
    assert "LLM_ALLOW_REMOTE is true" in result.stderr
    assert "llm.example.com" not in result.output  # the URL is never echoed


# ------------------------------------------------------------------ failures


def test_ask_llm_unavailable_is_a_clean_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(monkeypatch, cli_settings(llm_provider="openai_compat", injection_quarantine=True))
    patch_services(monkeypatch, fake_server_llm("extractive-good", fail=True))
    result = ask()
    assert result.exit_code == 1
    assert "LLM unavailable" in result.stderr
    assert "ZQX-QUESTION-MARKER" not in result.output
    assert "Traceback" not in result.output
    assert isinstance(result.exception, SystemExit)  # not an uncaught exception


def test_ask_unknown_user_never_opens_services(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = patch_services(monkeypatch)
    result = ask(user="mallory")
    assert result.exit_code == 2
    assert "unknown user" in result.output
    assert "iris" in result.output  # the valid users are listed
    assert calls == []


@pytest.mark.parametrize("k", ["0", "21", "-1"])
def test_ask_k_out_of_range(monkeypatch: pytest.MonkeyPatch, k: str) -> None:
    calls = patch_services(monkeypatch)
    assert ask("--k", k).exit_code == 2
    assert calls == []


@pytest.mark.parametrize("question", ["", "   ", "x" * 2001])
def test_ask_bad_question(monkeypatch: pytest.MonkeyPatch, question: str) -> None:
    calls = patch_services(monkeypatch)
    result = ask(question=question)
    assert result.exit_code == 2
    assert calls == []


def test_ask_requires_user() -> None:
    assert ask(user=None).exit_code == 2


def test_ask_without_openfga_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(monkeypatch, make_settings())
    calls = patch_services(monkeypatch)
    result = ask()
    assert result.exit_code == 1
    assert "nkrag seed" in result.stderr
    assert calls == []


def test_ask_invalid_settings_never_echo_the_url(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Settings:
        return Settings(_env_file=None, llm_base_url="https://secret-host.example.org/v1")

    monkeypatch.setattr(cli_main, "_fresh_settings", broken)
    result = ask()
    assert result.exit_code == 1
    assert "LLM_BASE_URL" in result.stderr
    assert "secret-host" not in result.output


# ------------------------------------------------------------------ output hygiene


class EscapeLLM:
    """A hostile model: terminal escape sequences, carriage return, bidi override in the answer."""

    name = "escape"

    async def answer(self, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer:
        text = "\x1b[31mRED\x1b[0m \x1b]0;pwned\x07 line\rOVERWRITE \u202eevil\x00 [S1]"
        return DraftAnswer(text, ("S1",))


def test_ask_strips_terminal_control_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_services(monkeypatch, lambda settings: EscapeLLM())
    result = ask()
    assert result.exit_code == 0, result.output
    for bad in ("\x1b", "\r", "\x07", "\x00", "\u202e"):
        assert bad not in result.output
    assert "RED" in result.stdout
    assert "OVERWRITE" in result.stdout


def test_clean_text_keeps_newline_and_tab_drops_the_rest() -> None:
    assert clean_text("a\tb\nc\x1bd\x85e\u202ef\r") == "a\tb\ncdef"


def test_format_answer_cleans_titles_and_flags_injection() -> None:
    lines = format_answer(
        "hello\x1b[2J",
        [AskedCitation("S1", "Evil\x1b[31m Title", 3, True), AskedCitation("S2", "Plain", 0, False)],
        latency_ms=12,
        provider="openai_compat",
        model="m",
        quarantined=2,
    )
    text = "\n".join(lines)
    assert "\x1b" not in text
    assert "[S1] Evil[31m Title (chunk 3)  [injection flag]" in text
    assert "[S2] Plain (chunk 0)" in text
    assert "2 source(s) withheld pending a safety review" in text
    assert lines[-1] == "Provider: openai_compat (m)   latency: 12 ms"


class ClosableLLM:
    name = "closable"
    closed = 0

    async def answer(self, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer:
        return DraftAnswer("ok [S1]", ("S1",))

    async def aclose(self) -> None:
        type(self).closed += 1


def test_ask_leaves_closing_to_open_services(monkeypatch: pytest.MonkeyPatch) -> None:
    ClosableLLM.closed = 0
    patch_services(monkeypatch, lambda settings: ClosableLLM())
    assert ask().exit_code == 0
    assert ClosableLLM.closed == 1


def test_ask_leaves_closing_to_open_services_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class Failing(ClosableLLM):
        async def answer(self, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer:
            raise LLMUnavailable("LLM unavailable")

    Failing.closed = 0
    patch_services(monkeypatch, lambda settings: Failing())
    assert ask().exit_code == 1
    assert Failing.closed == 1


def test_ask_does_not_read_a_key_for_the_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(monkeypatch, cli_settings(llm_api_key=SecretStr("sk-never-printed")))
    patch_services(monkeypatch)
    result = ask()
    assert "sk-never-printed" not in result.output


# ------------------------------------------------------------------ command surface


def command_paths() -> list[list[str]]:
    group: Any = typer.main.get_command(cli_main.app)
    paths: list[list[str]] = []
    for name, cmd in group.commands.items():
        if hasattr(cmd, "commands"):
            paths.extend([name, sub] for sub in cmd.commands)
        else:
            paths.append([name])
    return paths


def test_new_commands_are_registered() -> None:
    names = {p[0] for p in command_paths()}
    assert {"ask", "llm-check"} <= names


@pytest.mark.parametrize("path", command_paths(), ids=" ".join)
def test_every_command_help_exits_zero(path: list[str]) -> None:
    result = runner.invoke(cli_main.app, [*path, "--help"])
    assert result.exit_code == 0, result.output
    assert "Usage" in result.output


def test_root_help_exits_zero() -> None:
    assert runner.invoke(cli_main.app, ["--help"]).exit_code == 0


def test_init_authz_store_is_still_importable_from_cli_main() -> None:
    # tests/integration/test_stack.py imports it from here.
    from cli.main import init_authz_store

    assert callable(init_authz_store)
