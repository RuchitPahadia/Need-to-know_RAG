"""`nkrag llm-check` and the bench helpers behind `scripts/bench_llm.py` (plan P1-C). No sockets: MockTransport and
the recording fake server over ASGITransport."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

import cli.llm_tools as tools
import cli.main as cli_main
from cli.llm_tools import (
    BenchRun,
    BenchSummary,
    bench_llm,
    format_bench,
    llm_check,
    percentile,
    settings_error_lines,
    synthetic_sources,
)
from core.config import Settings
from core.llm_local import OpenAICompatLLM
from eval.fake_llm_server import DEFAULT_MODEL
from eval.fake_llm_server import create_app as create_fake_llm
from tests.conftest import ROOT, make_settings

runner = CliRunner()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(cli_main, "configure_logging", lambda *_a, **_k: None)


def cfg(**kw: object) -> Settings:
    return make_settings(llm_provider="openai_compat", **kw)


def models_transport(*ids: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return httpx.Response(404)  # not an Ollama server
        assert request.url.path.endswith("/models")
        return httpx.Response(200, json={"object": "list", "data": [{"id": i} for i in ids]})

    return httpx.MockTransport(handler)


def refusing_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    return httpx.MockTransport(handler)


@pytest.fixture
def cli_llm(monkeypatch: pytest.MonkeyPatch) -> Callable[[Settings, httpx.AsyncBaseTransport], None]:
    """Point `nkrag llm-check` at `settings`, with `transport` standing in for the network."""

    def install(settings: Settings, transport: httpx.AsyncBaseTransport) -> None:
        monkeypatch.setattr(cli_main, "get_settings", lambda: settings)
        monkeypatch.setattr(cli_main, "_fresh_settings", lambda: settings)
        monkeypatch.setattr(tools, "make_llm", lambda s, **_kw: OpenAICompatLLM(s, transport=transport))

    return install


# ------------------------------------------------------------------ llm_check (async core)


async def test_check_ok() -> None:
    result = await llm_check(cfg(), transport=models_transport(DEFAULT_MODEL, "other"))
    assert result.ok
    assert result.lines == (f"OK: server reachable, model {DEFAULT_MODEL} is available",)
    assert result.warnings == (
        "a real LLM is configured with INJECTION_QUARANTINE off: flagged chunks reach the model",
    )


async def test_check_against_the_fake_server() -> None:
    app = create_fake_llm("extractive-good")
    result = await llm_check(cfg(injection_quarantine=True), transport=httpx.ASGITransport(app=app))
    assert result.ok
    assert result.warnings == ()


async def test_check_model_not_listed_is_not_ready() -> None:
    result = await llm_check(cfg(injection_quarantine=True), transport=models_transport("llama3:8b"))
    assert not result.ok
    assert result.lines[0].startswith("NOT READY")
    assert "pull it first" in " ".join(result.warnings)


async def test_check_warns_on_a_thinking_tag() -> None:
    settings = cfg(injection_quarantine=True, llm_model="qwen3:4b")
    result = await llm_check(settings, transport=models_transport("qwen3:4b"))
    assert result.ok  # reachable and served; the tag is only a warning
    assert (
        result.warnings.count(
            "LLM_MODEL is a thinking-only build (bare qwen3:4b or a '-thinking' tag); use an instruct tag"
        )
        == 1
    )


async def test_check_warns_when_the_endpoint_is_remote() -> None:
    settings = cfg(injection_quarantine=True, llm_base_url="https://llm.example.com/v1", llm_allow_remote=True)
    result = await llm_check(settings, transport=models_transport(DEFAULT_MODEL))
    assert result.ok
    text = " ".join(result.warnings)
    assert "LLM_ALLOW_REMOTE is true" in text
    assert "not a loopback address" in text
    assert "example.com" not in text + " ".join(result.lines)


async def test_check_unreachable() -> None:
    result = await llm_check(cfg(injection_quarantine=True), transport=refusing_transport())
    assert not result.ok
    assert result.lines == ("FAILED: LLM server unreachable or unusable",)


async def test_check_server_error_is_unusable() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(500, text="ZQX-BODY"))
    result = await llm_check(cfg(injection_quarantine=True), transport=transport)
    assert not result.ok
    assert "ZQX-BODY" not in " ".join(result.lines + result.warnings)


async def test_check_rejects_a_mutated_remote_endpoint_without_echoing_it() -> None:
    # model_copy skips validators: the provider's own egress check is the last line of defence.
    settings = cfg(injection_quarantine=True).model_copy(update={"llm_base_url": "https://evil.example.net/v1"})
    result = await llm_check(settings, transport=models_transport(DEFAULT_MODEL))
    assert not result.ok
    assert "rejected" in result.lines[-1]
    assert "evil.example.net" not in " ".join(result.lines + result.warnings)


async def test_check_notes_a_non_local_provider() -> None:
    result = await llm_check(make_settings(), transport=models_transport(DEFAULT_MODEL))
    assert result.lines[0].startswith("note: LLM_PROVIDER is 'stub'")
    assert result.ok


# ------------------------------------------------------------------ GPU split (Ollama /api/ps)


def ps_transport(ps: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return ps(request)
        return httpx.Response(200, json={"data": [{"id": DEFAULT_MODEL}]})

    return httpx.MockTransport(handler)


def ps_body(size: object, size_vram: object, name: str = DEFAULT_MODEL) -> Callable[[httpx.Request], httpx.Response]:
    entry = {"name": name, "model": name, "size": size, "size_vram": size_vram}
    return lambda request: httpx.Response(200, json={"models": [entry]})


@pytest.mark.parametrize(("size_vram", "percent"), [(660, 66), (0, 0), (999, 99)])
async def test_check_warns_on_a_partial_gpu_split(size_vram: int, percent: int) -> None:
    result = await llm_check(cfg(injection_quarantine=True), transport=ps_transport(ps_body(1000, size_vram)))
    assert result.ok
    assert len(result.warnings) == 1
    assert f"only partly on the GPU ({percent}% in VRAM)" in result.warnings[0]


def refuse(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("boom", request=request)


@pytest.mark.parametrize(
    "ps",
    [
        ps_body(1000, 1000),
        ps_body(1000, 10, name="other:7b"),
        ps_body("1000", 10),
        ps_body(1000, None),
        lambda request: httpx.Response(200, json={"models": []}),
        lambda request: httpx.Response(200, json={"models": "nope"}),
        lambda request: httpx.Response(200, json=[1]),
        lambda request: httpx.Response(200, text="not json"),
        lambda request: httpx.Response(404),
        refuse,
    ],
    ids=["all-vram", "other-model", "str-size", "no-vram", "idle", "bad-type", "list", "garbage", "404", "down"],
)
async def test_check_is_silent_and_ok_without_a_partial_split(
    ps: Callable[[httpx.Request], httpx.Response],
) -> None:
    result = await llm_check(cfg(injection_quarantine=True), transport=ps_transport(ps))
    assert result.ok
    assert result.warnings == ()


async def test_check_asks_ps_on_the_server_root() -> None:
    seen: list[str] = []

    def ps(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(404)

    await llm_check(cfg(), transport=ps_transport(ps))
    assert seen == ["http://127.0.0.1:11434/api/ps"]


# ------------------------------------------------------------------ CLI


def test_cli_check_ok(cli_llm: Callable[..., None]) -> None:
    cli_llm(cfg(injection_quarantine=True), models_transport(DEFAULT_MODEL))
    result = runner.invoke(cli_main.app, ["llm-check"])
    assert result.exit_code == 0, result.output
    assert f"OK: server reachable, model {DEFAULT_MODEL} is available" in result.stdout
    assert result.stderr == ""


def test_cli_check_warns_on_stderr(cli_llm: Callable[..., None]) -> None:
    cli_llm(cfg(llm_model="qwen3:4b"), models_transport("qwen3:4b"))
    result = runner.invoke(cli_main.app, ["llm-check"])
    assert result.exit_code == 0
    assert "WARNING: LLM_MODEL is a thinking-only build" in result.stderr
    assert "WARNING: a real LLM is configured with INJECTION_QUARANTINE off" in result.stderr


def test_cli_check_remote_warns(cli_llm: Callable[..., None]) -> None:
    cli_llm(
        cfg(injection_quarantine=True, llm_base_url="http://203.0.113.9:8000/v1", llm_allow_remote=True),
        models_transport(DEFAULT_MODEL),
    )
    result = runner.invoke(cli_main.app, ["llm-check"])
    assert result.exit_code == 0
    assert "not a loopback address" in result.stderr
    assert "203.0.113.9" not in result.output


def test_cli_check_unreachable_exits_1(cli_llm: Callable[..., None]) -> None:
    cli_llm(cfg(injection_quarantine=True), refusing_transport())
    result = runner.invoke(cli_main.app, ["llm-check"])
    assert result.exit_code == 1
    assert "FAILED" in result.stdout
    assert "Traceback" not in result.output


def test_cli_check_model_missing_exits_1(cli_llm: Callable[..., None]) -> None:
    cli_llm(cfg(injection_quarantine=True), models_transport("other"))
    result = runner.invoke(cli_main.app, ["llm-check"])
    assert result.exit_code == 1
    assert "NOT READY" in result.stdout


def test_cli_check_cloud_tag_without_the_flag_is_a_clean_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    def build() -> Settings:
        return Settings(_env_file=None, llm_provider="openai_compat", llm_model="qwen3-coder:480b-cloud")

    monkeypatch.setattr(cli_main, "get_settings", lambda: make_settings())
    monkeypatch.setattr(cli_main, "_fresh_settings", build)
    result = runner.invoke(cli_main.app, ["llm-check"])
    assert result.exit_code == 1
    assert "cloud" in result.stderr.lower()
    assert isinstance(result.exception, SystemExit)


def test_settings_error_lines_name_the_field() -> None:
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None, llm_timeout_s=0)
    assert settings_error_lines(info.value) == [
        "invalid setting llm_timeout_s: Input should be greater than or equal to 1"
    ]


# ------------------------------------------------------------------ UTF-8 output


class Tty(io.TextIOWrapper):
    def isatty(self) -> bool:
        return True


def redirected(monkeypatch: pytest.MonkeyPatch, platform: str, cls: type[io.TextIOWrapper]) -> io.TextIOWrapper:
    stream = cls(io.BytesIO(), encoding="cp1252")
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)
    return stream


def test_redirected_windows_output_is_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = redirected(monkeypatch, "win32", io.TextIOWrapper)
    tools.use_utf8_output()
    stream.write("\u2192 \u65e5 \ud800")
    stream.flush()
    assert stream.buffer.getvalue() == "\u2192 \u65e5 ?".encode()  # type: ignore[attr-defined]


@pytest.mark.parametrize(("platform", "cls"), [("linux", io.TextIOWrapper), ("win32", Tty)])
def test_consoles_and_other_platforms_are_left_alone(
    monkeypatch: pytest.MonkeyPatch, platform: str, cls: type[io.TextIOWrapper]
) -> None:
    stream = redirected(monkeypatch, platform, cls)
    tools.use_utf8_output()
    assert stream.encoding == "cp1252"


def test_an_explicit_pythonioencoding_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = redirected(monkeypatch, "win32", io.TextIOWrapper)
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    tools.use_utf8_output()
    assert stream.encoding == "cp1252"


def test_cli_check_switches_output_encoding(monkeypatch: pytest.MonkeyPatch, cli_llm: Callable[..., None]) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(tools, "use_utf8_output", lambda: calls.append(True))
    cli_llm(cfg(), models_transport(DEFAULT_MODEL))
    assert runner.invoke(cli_main.app, ["llm-check"]).exit_code == 0
    assert calls == [True]


# ------------------------------------------------------------------ percentile and synthetic prompts


def test_percentile_nearest_rank() -> None:
    assert percentile([5.0], 0.95) == 5.0
    assert percentile([3.0, 1.0, 2.0], 0.5) == 2.0
    assert percentile([float(i) for i in range(1, 21)], 0.95) == 19.0
    assert percentile([1.0, 2.0, 9.0], 0.95) == 9.0  # few runs: p95 is the slowest


def test_synthetic_sources_are_fixed_size_and_deterministic() -> None:
    a = synthetic_sources(3, 500)
    b = synthetic_sources(3, 500)
    assert [s.handle for s in a] == ["S1", "S2", "S3"]
    assert all(len(s.hit.text) == 500 for s in a)
    assert [(s.hit.chunk_id, s.hit.text) for s in a] == [(s.hit.chunk_id, s.hit.text) for s in b]


# ------------------------------------------------------------------ bench


def sse(*events: dict[str, Any] | str) -> bytes:
    lines = [f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events]
    return "".join(lines).encode()


def content_event(text: str) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": {"content": text}}]}


def stream_response(prompt_tokens: int = 100, completion_tokens: int = 21) -> httpx.Response:
    body = sse(
        {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]},
        content_event("ZQX-SECRET-REPLY"),
        content_event("more"),
        {"choices": [], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}},
        "[DONE]",
    )
    return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})


def ticking_clock(*values: float) -> Callable[[], float]:
    it: Iterator[float] = iter(values)
    return lambda: next(it)


async def test_bench_measures_prefill_and_decode() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return stream_response()

    # per run: started, first token, finished -> ttft 0.5 s, total 2.5 s
    summary = await bench_llm(
        cfg(),
        runs=2,
        warmup=0,
        transport=httpx.MockTransport(handler),
        clock=ticking_clock(0.0, 0.5, 2.5, 10.0, 11.0, 14.0),
    )
    assert summary.ok
    assert summary.failures == 0
    assert [round(r.total_s, 2) for r in summary.runs] == [2.5, 4.0]
    assert summary.runs[0].to_first_token_tps == pytest.approx(200.0)  # 100 prompt tokens / 0.5 s
    assert summary.runs[0].decode_tps == pytest.approx(10.0)  # 20 further tokens / 2.0 s
    assert summary.prompt_tokens == 100
    # The body is the production request, streamed.
    body = json.loads(seen[0].content)
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["response_format"]["type"] == "json_schema"
    assert str(seen[0].url) == "http://127.0.0.1:11434/v1/chat/completions"
    lines = format_bench(summary)
    text = "\n".join(lines)
    assert "p50" in text
    assert "p95 4.00 s" in text
    # median of 100/0.5 and 100/1.0
    assert "prompt tokens / time to first token  150 tok/s" in text
    assert "prefill  " not in text
    assert "ZQX-SECRET-REPLY" not in text
    assert "Employees accrue" not in text


async def test_bench_sends_a_fresh_nonce_per_request_and_discards_warmup() -> None:
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return stream_response()

    summary = await bench_llm(
        cfg(), runs=3, warmup=2, sources=2, chunk_chars=300, transport=httpx.MockTransport(handler)
    )
    assert len(bodies) == 5
    assert len(set(bodies)) == 5  # no two alike, so no prompt cache can answer a measured run
    nonces = [re.search(rb"<<<END ([0-9a-f]+)>>>", body) for body in bodies]
    assert all(nonces)
    assert len({body.replace(m.group(1), b"N") for body, m in zip(bodies, nonces, strict=True) if m}) == 1
    assert len(summary.runs) == 3


async def test_bench_counts_failures_and_reports_no_runs() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(500, text="ZQX-ERROR-BODY"))
    summary = await bench_llm(cfg(), runs=2, warmup=1, transport=transport)
    assert not summary.ok
    assert summary.failures == 2
    text = "\n".join(format_bench(summary))
    assert "no successful runs" in text
    assert "ZQX-ERROR-BODY" not in text


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, "request (6390 tokens) exceeds the available context size (4096 tokens) ZQX", "longer than the server"),
        (400, '{"error":{"type":"exceed_context_size_error","message":"ZQX"}}', "longer than the server"),
        (400, "invalid reasoning_effort ZQX", "rejected the request"),
        (503, "ZQX", "HTTP 503"),
    ],
)
async def test_bench_explains_http_failures_without_echoing_the_body(status: int, body: str, expected: str) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(status, text=body))
    summary = await bench_llm(cfg(), runs=3, warmup=1, transport=transport)
    assert summary.failures == 3
    assert len(summary.failure_notes) == 1
    text = "\n".join(format_bench(summary))
    assert "0 ok / 3 failed" in text
    assert expected in text
    assert "ZQX" not in text


async def test_bench_transport_error_is_a_failed_run() -> None:
    summary = await bench_llm(cfg(), runs=1, warmup=0, transport=refusing_transport())
    assert summary.failures == 1
    assert not summary.ok


async def test_bench_without_usage_reports_na() -> None:
    body = sse(content_event("a"), content_event("b"), "[DONE]")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))
    summary = await bench_llm(cfg(), runs=1, warmup=0, transport=transport, clock=ticking_clock(0.0, 0.1, 0.4))
    assert summary.ok
    text = "\n".join(format_bench(summary))
    assert "time to first token  n/a" in text
    assert "decode   n/a" in text


async def test_bench_refuses_a_remote_endpoint_that_is_not_allowed() -> None:
    settings = cfg().model_copy(update={"llm_base_url": "https://evil.example.net/v1"})
    with pytest.raises(ValueError, match="loopback"):
        await bench_llm(settings, runs=1, warmup=0, transport=refusing_transport())


async def test_bench_sends_the_key_only_to_the_pinned_endpoint() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return stream_response()

    from pydantic import SecretStr

    settings = cfg(llm_api_key=SecretStr("sk-bench-key"))
    await bench_llm(settings, runs=1, warmup=0, transport=httpx.MockTransport(handler))
    assert seen[0].headers["authorization"] == "Bearer sk-bench-key"


def test_format_bench_handles_missing_ttft() -> None:
    summary = BenchSummary((BenchRun(2.0, None, 50, 10),), 0, 4, 1200, "m", 50)
    text = "\n".join(format_bench(summary))
    assert "time to first token  p50 n/a" in text


# ------------------------------------------------------------------ scripts/bench_llm.py


def load_script() -> Any:
    spec = importlib.util.spec_from_file_location("bench_llm_script", Path(ROOT) / "scripts" / "bench_llm.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bench_script_wires_arguments_and_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = load_script()
    captured: dict[str, Any] = {}

    async def fake_bench(settings: Settings, **kw: Any) -> BenchSummary:
        captured.update(kw)
        return BenchSummary((BenchRun(1.0, 0.2, 80, 11),), 0, kw["sources"], kw["chunk_chars"], "m", 80)

    monkeypatch.setattr(script, "get_settings", lambda: cfg())
    monkeypatch.setattr(script, "bench_llm", fake_bench)
    assert script.main(["--runs", "2", "--sources", "3", "--chunk-chars", "400", "--warmup", "0"]) == 0
    assert captured == {"runs": 2, "sources": 3, "chunk_chars": 400, "warmup": 0}
    assert "latency" in capsys.readouterr().out

    async def failing_bench(settings: Settings, **kw: Any) -> BenchSummary:
        return BenchSummary((), 3, 4, 1200, "m", None)

    monkeypatch.setattr(script, "bench_llm", failing_bench)
    assert script.main([]) == 1

    async def rejected(settings: Settings, **kw: Any) -> BenchSummary:
        raise ValueError("rejected")

    monkeypatch.setattr(script, "bench_llm", rejected)
    assert script.main([]) == 1
    assert "rejected" in capsys.readouterr().err


def test_bench_script_rejects_bad_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    script = load_script()
    with pytest.raises(SystemExit) as info:
        script.main(["--runs", "0"])
    assert info.value.code == 2
