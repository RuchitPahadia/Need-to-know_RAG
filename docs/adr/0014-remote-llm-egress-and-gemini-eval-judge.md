# 0014. Remote LLM egress policy and the Gemini eval-only judge

- Status: Accepted
- Date: 2026-12-22
- Related: [0013](0013-local-first-free-llm-stack.md), [0007](0007-llm-interface-stub-default.md) (amended by 0013),
  [THREAT_MODEL](../THREAT_MODEL.md) (A1, A7, T3, TB3)

## Context
Authorised chunks are the secrets the whole system exists to protect (THREAT_MODEL A1). ADR-0013 adds a local answer model,
so by default chunks go to a process on the same machine. The risk this ADR addresses is accidental or deliberate egress:
a mistyped base URL, a proxy variable, a model tag that a local server forwards to a hosted service, or a convenient free hosted
API used "just to test". Google's Gemini free tier is the concrete case: its terms state that unpaid-tier content is used to
improve products, human reviewers may read inputs and outputs, and users should not submit sensitive, confidential or
personal information (https://aistudio.google.com/docs/terms; research finding 5). Paying removes training use but violates
the $0 constraint. Free-tier rate limits are no longer published by Google; any figure for them is unverified.

## Decision

### A. Egress policy for any LLM provider (D8, D9 of the plan)
- The default `openai_compat` endpoint must be loopback. The Settings validator, re-run when the provider is constructed,
  parses the URL once with `httpx.URL` on the raw string and rejects control characters, backslashes and whitespace; allows
  only `http` or `https`; rejects embedded credentials; lowercases the host and strips a trailing dot; and accepts only exact
  membership in `{"127.0.0.1", "::1", "localhost"}`. No substring, `startswith` or `endswith` matching is used for loopback.
  `0.0.0.0` and `[::ffff:127.0.0.1]` are rejected.
- A non-loopback host needs the explicit setting `llm_allow_remote=true`. A startup warning is logged whenever it is on. An API
  key together with a non-loopback host also needs the flag.
- Any `googleapis.com` host (the host equals it or ends with `.googleapis.com`) is rejected **even when `llm_allow_remote` is
  true**: Gemini is never a serving provider and is not a value of `llm_provider`.
- **Cloud models relayed through a local server:** a model name matching `cloud` (case-insensitive, for example Ollama `-cloud`
  tags that a local server forwards to a hosted service) is rejected unless `llm_allow_remote=true`. Operators are also told to
  set `OLLAMA_NO_CLOUD=1`; its effect is **to be verified in P1-N**, and any use of server-reported "remote" model fields
  depends on that check.
- The httpx client ignores proxy environment variables (`trust_env=False`), does not follow redirects, and uses fixed
  timeouts and a response-size cap. Request and response bodies and keys are never logged.
- Hostnames are string-checked only. **There is no DNS-rebinding defence**: a name that resolves to a non-loopback address
  after the check is not caught. The rule is a guard against mistakes, not against a hostile resolver; this is documented in the
  threat model.
- **Audit endpoint class:** every audit row records `llm_endpoint_class` as `none` (no LLM called), `loopback` or `remote`
  (ADR-0013 D18), so an operator can prove after the fact that no chunk left the box.
- Residual: the loopback rule says nothing about what the local server does with a request (a `-cloud` model, or a server that
  has been configured to proxy). That is why the cloud-model check and the audit class exist.

### B. Gemini as an eval-only judge (D15; stretch lane P3-S, lowest priority, cut first)
> **Note, 2026-12-22:** the Gemini judge is not built. There is no `eval/judge_gemini.py`; the lane (P3-S) is deferred at the
> user's request and the external API part is left empty, to be decided later. The rules below stay as the policy any such
> implementation has to meet.

Gemini may be used, if at all, only to judge answers on the **synthetic Brackenfold corpus**, never to serve answers.
- It is never an `llm_provider`, never reads `Settings`, never runs in CI or in tests (tests use mocks), and never sees chunks
  from any real index.
- Code lives only in `eval/judge_gemini.py`, imported only through a lazy registry in `eval/judge.py`. Static tests assert that
  `core/`, `api/`, `worker/`, `cli/` and `classifier/` never import it nor mention the Gemini endpoint.
- Enabling it needs **all** of: the CLI flag `--judge gemini`; `GEMINI_API_KEY` read from `os.environ` only; an environment
  variable `NKRAG_ALLOW_GEMINI_SYNTHETIC` set to the exact acknowledgement string that the lane defines (it states that
  free-tier data is used by Google); a judge model id from `GEMINI_JUDGE_MODEL` (no default, names change); an eval database named
  exactly `nkrag_eval` whose documents equal the synthetic corpus; and a **per-request provenance gate** under which the premise
  text must be a normalised substring of a synthetic document body and the question must be in the synthetic question set,
  otherwise the request is refused before any HTTP call.
- Fixed base URL on the Google generative-language endpoint; the judge prompt asks for JSON that is validated locally; the
  client is throttled (default 5 requests per minute, with 429 backoff), results are cached on disk, and a run is capped at
  40 calls. Delimiters are neutralised in the judge prompt.
- Judge outputs are never used as training or distillation labels (Google's terms forbid developing competing models).
- A loud startup warning is printed, and the same warning appears in `.env.example` and `docs/EVALUATION.md`. Gemini numbers
  are labelled "indicative, opt-in, synthetic corpus only".
- The free default groundedness scorer is HHEM (ADR-0013 D13). If the lane is cut, this section of the ADR stays as policy and
  nothing else changes.

## Alternatives considered
- *Allow Gemini or another hosted free tier for serving:* the free-tier terms conflict with the need-to-know premise. Rejected.
- *Allow remote endpoints without a flag, relying on documentation:* one mistyped URL would send authorised chunks off the box.
  Rejected; the flag plus the audit class is cheap.
- *Resolve DNS and check the address:* adds a network side effect to settings validation and still races (rebinding). Rejected;
  documented as a limit.
- *A Gemini judge with no provenance gate:* relies on operator discipline alone. Rejected.
- *No hosted judge at all:* the simplest option and the plan's default; the Gemini lane is optional and can be dropped without
  affecting anything else.

## Consequences
- Chunks stay on the machine unless an operator makes a deliberate, visible, audited choice. Misconfiguration fails at startup,
  not at query time.
- The validator is a string rule: it is not a defence against DNS rebinding or a compromised local server.
- The provenance gate limits the Gemini judge to synthetic text; it does not make the free tier safe for real documents and
  must never be relaxed to do so.
- More settings and tests to maintain (validator cases, static AST tests); both are small and offline.
