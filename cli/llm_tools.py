"""Logic behind `nkrag ask`, `nkrag llm-check` and `scripts/bench_llm.py` (plan P1-C).

Kept out of `cli/main.py` so the commands stay thin and every piece is testable with fakes. Rules shared by all of it:

* No content in output or logs. Neither the question, chunk text, response bodies nor keys are ever printed on an
  error path; failures are generic ("LLM unavailable").
* Anything shown on a terminal that came from a document or a model goes through `clean_text` first: `core.answer.
  sanitize` makes model output inert as markdown/HTML, but it does not remove terminal escape sequences.
* Redirected output on Windows is UTF-8 (`use_utf8_output`), so a non-ANSI character cannot crash a command.
* The bench talks to exactly the endpoint `OpenAICompatLLM` validated (loopback unless LLM_ALLOW_REMOTE), with the
  same hardened client settings (no proxies from the environment, no redirects).
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import sys
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx
import yaml
from pydantic import ValidationError

from core.config import Settings
from core.llm import LLMUnavailable, SourceChunk
from core.llm_local import LLMCheck, OpenAICompatLLM, security_warnings
from core.types import ChunkHit

BENCH_QUESTION = "How many vacation days does a new employee get per year?"
MAX_STREAM_BYTES = 1_048_576
MAX_ERROR_BYTES = 8_192  # only scanned for the context-size error, never printed
# Bidirectional-override characters can visually reorder a line; they are format (Cf) characters, not controls.
_BIDI = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c\u2028\u2029")


# ------------------------------------------------------------------ shared helpers


def clean_text(text: str) -> str:
    """Drop control characters (ESC, CR, C1, NUL...) and bidi overrides; keep newline and tab."""
    return "".join(ch for ch in text if ch in "\n\t" or (unicodedata.category(ch) != "Cc" and ch not in _BIDI))


def use_utf8_output() -> None:
    """Windows gives a redirected stream the ANSI code page, which cannot encode much of what a document or a model
    says. Switch redirected stdout/stderr to UTF-8. Consoles are left alone, as is an explicit PYTHONIOENCODING."""
    if sys.platform != "win32" or os.environ.get("PYTHONIOENCODING"):
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None and not stream.isatty():
            # "replace": model JSON can carry lone surrogates, which strict UTF-8 rejects.
            reconfigure(encoding="utf-8", errors="replace")


def settings_error_lines(exc: ValidationError) -> list[str]:
    """One generic line per invalid setting: the field name and the validator's own (value-free) message."""
    lines: list[str] = []
    for err in exc.errors(include_input=False, include_url=False):
        loc = ".".join(str(p) for p in err["loc"])
        lines.append(f"invalid setting {loc}: {err['msg']}" if loc else f"invalid settings: {err['msg']}")
    return lines


def sample_users(acl_path: Path) -> list[str] | None:
    """Users declared in an `acl.yaml` manifest (its `users:` list), or None when the file is absent/unreadable."""
    try:
        raw = yaml.safe_load(acl_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("users"), list):
        return None
    return [str(u) for u in raw["users"]]


def make_llm(settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> OpenAICompatLLM:
    """The seam tests patch to inject a transport. Raises ValueError when the egress rule rejects the settings."""
    return OpenAICompatLLM(settings, transport=transport)


# ------------------------------------------------------------------ nkrag llm-check


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    lines: tuple[str, ...]
    warnings: tuple[str, ...]


def _dedupe(items: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))


def _check_lines(check: LLMCheck) -> list[str]:
    if check.model_available:
        return [f"OK: server reachable, model {check.model} is available"]
    return [f"NOT READY: server reachable, but model {check.model} is not listed ({len(check.models)} model(s) found)"]


async def llm_check(settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> CheckResult:
    """Probe the configured LLM server (`GET /models`). `ok` is False when the server is unreachable, the endpoint
    is rejected by the egress rule, or the configured model is not served."""
    warnings = list(security_warnings(settings))
    lines: list[str] = []
    if settings.llm_provider != "openai_compat":
        lines.append(
            f"note: LLM_PROVIDER is {settings.llm_provider!r}; `nkrag ask` and the API will not call this server "
            "until LLM_PROVIDER=openai_compat"
        )
    try:
        llm = make_llm(settings, transport=transport)
    except ValueError:
        # check_llm_endpoint's messages are generic by design, but the URL itself is never echoed.
        return CheckResult(
            False,
            (
                *lines,
                "FAILED: the LLM endpoint settings are rejected (check LLM_BASE_URL, LLM_MODEL, LLM_ALLOW_REMOTE)",
            ),
            _dedupe(warnings),
        )
    try:
        if llm.endpoint_class == "remote":
            warnings.append("LLM_BASE_URL is not a loopback address: authorised chunks would leave this machine")
        try:
            check = await llm.check()
        except LLMUnavailable:
            return CheckResult(False, (*lines, "FAILED: LLM server unreachable or unusable"), _dedupe(warnings))
        warnings.extend(check.warnings)
        offload = await llm.gpu_offload_warning()
        if offload:
            warnings.append(offload)
        lines.extend(_check_lines(check))
        return CheckResult(check.model_available, tuple(lines), _dedupe(warnings))
    finally:
        await llm.aclose()


# ------------------------------------------------------------------ nkrag ask


@dataclass(frozen=True)
class AskedCitation:
    handle: str
    title: str
    ordinal: int
    injection_flag: bool


def format_answer(
    text: str,
    citations: Sequence[AskedCitation],
    *,
    latency_ms: int,
    provider: str,
    model: str | None,
    quarantined: int = 0,
) -> list[str]:
    """Terminal lines for one answer. Every document- or model-derived string is cleaned."""
    lines = ["Answer:", clean_text(text), ""]
    if citations:
        lines.append("Sources:")
        for c in citations:
            flag = "  [injection flag]" if c.injection_flag else ""
            lines.append(f"  [{clean_text(c.handle)}] {clean_text(c.title)} (chunk {c.ordinal}){flag}")
    else:
        lines.append("Sources: none cited")
    if quarantined:
        lines.append(f"{quarantined} source(s) withheld pending a safety review")
    who = provider if not model else f"{provider} ({model})"
    lines.append(f"Provider: {clean_text(who)}   latency: {latency_ms} ms")
    return lines


# ------------------------------------------------------------------ nkrag bench (scripts/bench_llm.py)


@dataclass(frozen=True)
class BenchRun:
    total_s: float
    ttft_s: float | None  # time to the first streamed token: queueing, prompt processing and overhead
    prompt_tokens: int | None
    completion_tokens: int | None

    @property
    def to_first_token_tps(self) -> float | None:
        """Prompt tokens per second of time to first token. Lower than the server's pure prefill rate."""
        if self.ttft_s is None or self.ttft_s <= 0 or not self.prompt_tokens:
            return None
        return self.prompt_tokens / self.ttft_s

    @property
    def decode_tps(self) -> float | None:
        if self.ttft_s is None or not self.completion_tokens or self.completion_tokens < 2:
            return None
        elapsed = self.total_s - self.ttft_s
        return (self.completion_tokens - 1) / elapsed if elapsed > 0 else None


@dataclass(frozen=True)
class BenchSummary:
    runs: tuple[BenchRun, ...]
    failures: int
    sources: int
    chunk_chars: int
    model: str
    prompt_tokens: int | None
    failure_notes: tuple[str, ...] = ()  # fixed text explaining the failed runs; never any server text

    @property
    def ok(self) -> bool:
        return bool(self.runs)


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile (q in 0..1); with few runs p95 is simply the slowest run. Needs a non-empty input."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def synthetic_sources(count: int, chunk_chars: int) -> list[SourceChunk]:
    """Fixed-size, deterministic filler chunks (no real documents): the same prompt size on every run."""
    sentence = (
        "Employees accrue paid vacation monthly and may carry unused days into the next quarter with manager "
        "approval; requests are filed through the HR portal at least two weeks ahead. "
    )
    sources: list[SourceChunk] = []
    for i in range(1, count + 1):
        body = (f"Section {i}. " + sentence * (chunk_chars // len(sentence) + 1))[:chunk_chars]
        hit = ChunkHit(
            uuid5(NAMESPACE_URL, f"nkrag-bench-{i}"),
            uuid5(NAMESPACE_URL, f"nkrag-doc-{i}"),
            f"Bench {i}",
            body,
            0,
            None,
            0.5,
        )
        sources.append(SourceChunk(f"S{i}", hit))
    return sources


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_stream_line(line: str) -> tuple[bool, dict[str, Any] | None]:
    """(is_done, event) for one SSE line; non-data lines and unparsable events give (False, None)."""
    if not line.startswith("data:"):
        return False, None
    payload = line[5:].strip()
    if payload == "[DONE]":
        return True, None
    try:
        event = json.loads(payload)
    except ValueError:
        return False, None
    return False, event if isinstance(event, dict) else None


def _delta_text(event: dict[str, Any]) -> str:
    try:
        delta = event["choices"][0]["delta"]
        return str(delta.get("content") or delta.get("reasoning") or delta.get("reasoning_content") or "")
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""


async def _explain_http_error(response: httpx.Response) -> str:
    """Fixed text for a non-200 reply. The body is read (capped) only to recognise the context-size error."""
    status = response.status_code
    if status != 400:
        return f"HTTP {status} from the server"
    raw = b""
    async for part in response.aiter_bytes():
        raw += part
        if len(raw) >= MAX_ERROR_BYTES:
            break
    if re.search(rb"exceed[^\n]{0,80}context", raw[:MAX_ERROR_BYTES], re.IGNORECASE):
        return (
            "HTTP 400: the prompt is longer than the server's context window; lower --sources or --chunk-chars, "
            "or raise the server context (OLLAMA_CONTEXT_LENGTH, llama-server -c)"
        )
    return "HTTP 400: the server rejected the request (check LLM_MODEL, LLM_JSON_MODE, LLM_SEND_REASONING_EFFORT)"


async def _one_run(
    client: httpx.AsyncClient, url: str, body: dict[str, Any], timeout_s: float, clock: Callable[[], float]
) -> BenchRun | str:
    """One timed request, or the (fixed, content-free) reason it failed."""
    started = clock()
    ttft: float | None = None
    usage: dict[str, Any] = {}
    received = 0
    try:
        async with client.stream("POST", url, json=body, timeout=timeout_s) as response:
            if response.status_code != 200:
                return await _explain_http_error(response)
            async for line in response.aiter_lines():
                received += len(line)
                if received > MAX_STREAM_BYTES:
                    return "the reply was too large"
                done, event = _parse_stream_line(line)
                if done:
                    break
                if event is None:
                    continue
                if ttft is None and _delta_text(event):
                    ttft = clock() - started
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
    except httpx.TimeoutException:
        return "the request timed out (LLM_TIMEOUT_S)"
    except (httpx.HTTPError, OSError):
        return "could not talk to the server"
    return BenchRun(
        total_s=clock() - started,
        ttft_s=ttft,
        prompt_tokens=_int_or_none(usage.get("prompt_tokens")),
        completion_tokens=_int_or_none(usage.get("completion_tokens")),
    )


async def bench_llm(
    settings: Settings,
    *,
    runs: int = 5,
    sources: int = 4,
    chunk_chars: int = 1200,
    warmup: int = 1,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> BenchSummary:
    """Time `runs` production-shaped chat requests (the body `OpenAICompatLLM.build_request` produces for `sources`
    synthetic chunks of `chunk_chars`), streamed so the time to first token is separated from decode. Every request
    gets a fresh body with its own nonce, as in production, so the server's prompt cache cannot answer the prefill.
    `warmup` extra requests load the model and are discarded. Raises ValueError if the egress rule rejects the
    endpoint. Output is numbers only: no prompt, no reply."""
    llm = make_llm(settings, transport=transport)
    chunks = synthetic_sources(sources, chunk_chars)
    url = f"{str(httpx.URL(settings.llm_base_url)).rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {settings.llm_api_key.get_secret_value()}"} if settings.llm_api_key else {}
    results: list[BenchRun] = []
    failures = 0
    notes: dict[str, None] = {}  # ordered, de-duplicated
    try:
        async with httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False, headers=headers
        ) as client:
            for i in range(warmup + runs):
                body = llm.build_request(BENCH_QUESTION, chunks)
                body["stream"] = True
                body["stream_options"] = {"include_usage": True}
                outcome = await _one_run(client, url, body, settings.llm_timeout_s, clock)
                if i < warmup:
                    continue
                if isinstance(outcome, str):
                    failures += 1
                    notes[outcome] = None
                else:
                    results.append(outcome)
    finally:
        await llm.aclose()
    prompt_tokens = next((r.prompt_tokens for r in results if r.prompt_tokens), None)
    return BenchSummary(tuple(results), failures, sources, chunk_chars, llm.model, prompt_tokens, tuple(notes))


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _fmt(value: float | None, unit: str, digits: int = 1) -> str:
    return "n/a" if value is None else f"{value:.{digits}f} {unit}".rstrip()


def format_bench(summary: BenchSummary) -> list[str]:
    head = (
        f"model {summary.model}: {summary.sources} source(s) x {summary.chunk_chars} chars"
        f" (~{summary.prompt_tokens if summary.prompt_tokens is not None else 'unknown'} prompt tokens),"
        f" {len(summary.runs)} ok / {summary.failures} failed run(s)"
    )
    notes = [f"failed: {note}" for note in summary.failure_notes]
    if not summary.runs:
        return [head, "no successful runs", *notes]
    totals = [r.total_s for r in summary.runs]
    ttfts = [r.ttft_s for r in summary.runs if r.ttft_s is not None]
    to_first = [r.to_first_token_tps for r in summary.runs if r.to_first_token_tps is not None]
    decode = [r.decode_tps for r in summary.runs if r.decode_tps is not None]
    completion = [float(r.completion_tokens) for r in summary.runs if r.completion_tokens is not None]
    return [
        head,
        f"latency  p50 {percentile(totals, 0.5):.2f} s   p95 {percentile(totals, 0.95):.2f} s",
        f"time to first token  p50 {_fmt(_median(ttfts), 's', 2)}",
        f"prompt tokens / time to first token  {_fmt(_median(to_first), 'tok/s', 0)} (median; not pure prefill)",
        f"decode   {_fmt(_median(decode), 'tok/s')} (median)",
        f"completion tokens  median {_fmt(_median(completion), '', 0)}",
        *notes,
    ]
