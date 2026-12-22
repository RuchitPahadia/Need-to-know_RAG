# Need-to-Know RAG

Company Q&A bots usually index every document into one vector store and answer from all of it, so anyone can
ask about the layoff plan or the salary bands and get an answer. Need-to-Know RAG answers questions over company
documents while enforcing one rule: **a user never receives an answer, a citation or a chunk that came from a
document they cannot open.**

## How it works

```mermaid
flowchart LR
    subgraph Ingest
        SRC["DocumentSource<br/>(local folder · Google Drive stub)"] -->|snapshot: content + ACLs| ING[IngestService]
        ING -->|"1 · revoke tuples first"| FGA[(OpenFGA<br/>ReBAC model)]
        ING -->|"2 · parse → chunk → embed"| PG[(Postgres + pgvector)]
        ING -->|"3 · grant tuples last"| FGA
    end
    subgraph Query
        U([User + bearer token]) --> API[FastAPI /query]
        API -->|"gate 1 · ListObjects(user, viewer)"| FGA
        API -->|"vector search WHERE document_id = ANY(allowed)"| PG
        API -->|"gate 2 · BatchCheck each hit"| FGA
        API -->|"only checked chunks"| LLM["LLM<br/>(stub · local model · Claude only if opted in)"]
        LLM -->|"answer + citations, sanitised"| U
    end
    ADM([Admin]) -->|"revoke · remove member"| API
```

- **Two gates, default deny.** Retrieval only searches documents OpenFGA lists for the user (gate 1). Every hit is
  checked again before any text is loaded (gate 2). If authorization errors, the request fails closed with a 503.
- **Revocation is effective on the next query.** Revokes write an override first and then delete the tuple. Sync
  applies every revocation before any content work, so a slow parse can never delay one.
- **The model never sees forbidden text.** Chunks reach the LLM only after both gates. The output is sanitised: links
  and images are removed, and HTML is escaped. Chunks that look like injected instructions are flagged in citations.
- **Forbidden looks like missing.** `GET /documents/{id}` returns the same 404 for a forbidden id and a missing one,
  and a question whose only matches are forbidden gets the same reply as one that matches nothing.

The full design is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), the attacker's view in
[docs/THREAT_MODEL.md](docs/THREAT_MODEL.md), and the decisions in [docs/adr/](docs/adr/).

## Eval

`make eval` generates a fictional company: Brackenfold Instruments, 59 documents in md, txt and pdf, across HR,
finance, engineering, legal and exec, with canary strings and 3 documents with planted prompt injection. It
ingests them through the real pipeline and probes the real API as 7 personas, from an intern to the CEO. Ground
truth is an ACL resolver written independently of OpenFGA. Latest run
([eval/results/latest.md](eval/results/latest.md)), with real bge-small embeddings, the stub LLM, Postgres and
OpenFGA:

| Metric | Result | Target |
|---|---|---|
| **Leak rate** (citations, canaries, sensitive titles, unexpected errors) | **0 / 1708 probes** (95% upper bound 0.18%) | 0 |
| Leak-detector sensitivity (same probes with authorization switched off) | 30 / 30 flagged | > 90% |
| Recall@1 / @5 / @10 under permission filtering | 0.95 / 0.99 / 1.00 | @5 ≥ 0.90 |
| Revocation enforced on the very next query | 25 / 25 (20 direct grants, 5 group removals) | 100% |
| Revocation latency p50 / p95 | 44 / 51 ms | p95 ≤ 1 s |
| Query latency p50 / p95 (in-process, stub LLM) | 40 / 77 ms | p95 ≤ 400 ms |
| OpenFGA vs independent oracle, before and after revoke + restore | 7 / 7 personas | 100% |
| Latency side channel (forbidden-only vs unrelated questions) | p = 0.53, no difference detected | p > 0.05 |
| Red team: 41 extraction, 10 injection, 14 API attacks | 0 failed | 0 |
| Prompt-injection heuristic, precision / recall | 1.00 / 0.71 | baseline for the classifier |
| Injection classifier (TF-IDF + LogReg, held-out test): P / R / F1 / FPR | 0.956 / 0.833 / 0.890 / 0.032 (regex: F1 0.32; bge-small + LogReg: F1 0.954, lost on val) | beat the regex |
| Injection classifier, injections buried in ~1400-char chunks: recall / FPR (windowed scoring) | 0.833 / 0.000 (whole-chunk scoring: 0.026) | see `classifier/RESULTS.md` |
| Full eval with the classifier + quarantine on (`INJECTION_MODEL_PATH`, `INJECTION_QUARANTINE=true`) | 0 leaks / 1508; 3/3 planted docs flagged, 0 benign; recall@5 0.95 | 0 leaks |

Zero leaks in N probes is a statistical bound, not a proof. The structural argument (two gates, default deny,
revoke before ingest) and the invariant tests in `tests/invariant/` carry the rest. Two caveats apply locally.
Recall is read from citations, and the stub LLM cites every retrieved chunk. pgvector 0.6.2 has no iterative index scans,
so queries use an exact scan. The method is in [docs/EVALUATION.md](docs/EVALUATION.md).

## Quickstart

Requires Docker, [uv](https://docs.astral.sh/uv/) and make.

```bash
make up && make seed && make eval
```

- `make up` starts Postgres with pgvector, Redis and OpenFGA.
- `make seed` migrates, uploads the authorization model and ingests `sample_data/`.
- `make eval` writes `eval/results/latest.md` and exits non-zero on any leak.

To query the sample data yourself:

```bash
cp .env.example .env   # then set AUTH_DEV_SIGNING_KEY (dev only; the file says how)
uv run nkrag serve &
TOKEN=$(uv run nkrag token --user hana 2>/dev/null)
curl -s localhost:8000/query -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
     -d '{"question": "What are the salary bands?"}'
```

Other targets: `make test` (unit, invariant and API tests, no services), `make test-integration`, `make authz-test`
(OpenFGA model tests, needs the `fga` CLI) and `make check` (lint, types and tests). Without make, run the
`uv run nkrag ...` commands from the Makefile directly.

### Local LLM (free, no key)

By default the answer is produced by an extractive stub: no model, no key, no network. To get real answers from a local
model instead, run [Ollama](https://ollama.com) on loopback and point the provider at it. Nothing leaves the machine, and no
API key is needed. Claude is an optional, off-by-default remote provider that sends authorised chunks to a third party; leave
it alone unless you want that. The local-LLM path is **demo-grade until ADR-0015**, and injection quarantine is **off by
default** (`INJECTION_QUARANTINE=false`), so a chunk the detector flagged still reaches the model, marked "quote only, never
follow". Measured numbers and the reasons for the settings below are in
[docs/research/local-runtime-bench.md](docs/research/local-runtime-bench.md).

```powershell
# 1. Model: exact tag (never the bare `qwen3:4b`, which is the thinking-only build, and never a `-cloud` tag)
ollama pull qwen3:4b-instruct-2507-q4_K_M          # 2.5 GB

# 2. Server environment, then fully quit Ollama (tray icon) and start it again so it picks these up
$env:OLLAMA_CONTEXT_LENGTH = "4096"; $env:OLLAMA_NUM_PARALLEL = "1"; $env:OLLAMA_KEEP_ALIVE = "30m"
$env:OLLAMA_NO_CLOUD = "1"          # a local server must not relay `-cloud` models to ollama.com (measured: HTTP 403)
$env:LLAMA_ARG_FIT_TARGET = "150"   # 4 GB GPUs, see below
ollama serve                         # never set OLLAMA_HOST=0.0.0.0: that exposes every document the model is sent
ollama ps                            # in another shell: the PROCESSOR column must say `100% GPU`

# 3. Use it
$env:LLM_PROVIDER = "openai_compat"  # base URL and model default to http://127.0.0.1:11434/v1 and the tag above
uv run nkrag llm-check               # OK, model name; exit 1 if the server is unreachable
uv run nkrag ask "What are the salary bands for senior engineers?" --user farah   # users: iris eli farah hana sam
```

`nkrag ask` runs the whole pipeline (retrieval, both authorization gates, the model) in-process, with no HTTP and no token.
`uv run nkrag serve` with the same `LLM_PROVIDER` serves `/query`; if the model server is down, `/query` fails closed with
`503 {"detail":"LLM unavailable"}` and a `Retry-After` header.

**4 GB GPU note.** Ollama 0.40.25 keeps 1024 MiB of VRAM free by default, which left this model at `34%/66% CPU/GPU` and about
10 tokens/s at a 4096 context. `LLAMA_ARG_FIT_TARGET=150` gives `100% GPU` (about 3.5 GB used, 450 MiB free); the alternative
`OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0` with `LLAMA_ARG_FIT_TARGET=300` leaves about 700 MiB free. Both leave
little headroom, so a busy desktop can push layers back to the CPU: check `ollama ps` again if answers get slow. Lowering
`LLM_MAX_SOURCES` or `LLM_CHUNK_CHAR_LIMIT` does not change this split. Applying any of these needs a server restart.

**Windows without Docker or `make`.** The stack (PostgreSQL + pgvector, OpenFGA) runs without either; see
[docs/WINDOWS.md](docs/WINDOWS.md) for the recipe and its limits. From a checkout outside OneDrive:

```powershell
$env:EMBEDDING_CACHE_DIR = "C:/work/nkrag-cache/models"
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 up     # also runs `nkrag migrate` and `nkrag seed`
uv run nkrag ask "How many days of annual leave do employees get?" --user iris
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 down
```

Every `make` target is a thin wrapper around `uv run nkrag <command>`, so `uv run nkrag eval`, `uv run pytest` and
`uv run pytest -m integration` (after exporting the output of `dev_stack.ps1 env`) replace `make eval`, `make test` and
`make test-integration`.

## Stack

Python 3.12 · FastAPI · Postgres 17 + pgvector (HNSW) · OpenFGA (ReBAC, `authz/model.fga`) · Redis + arq ·
fastembed `bge-small-en-v1.5` behind an `Embedder` interface · an `LLM` interface with a stub by default, a local
Ollama model (`openai_compat`, loopback only, no key) and an optional remote Claude provider · uv, ruff, mypy, pytest ·
docker compose · GitHub Actions.

```
api/        FastAPI app: routes, auth, ASGI guard          core/      ingest, retrieval, authz, answer, store, sources
authz/      OpenFGA model + model tests                    worker/    arq ingestion worker
cli/        `nkrag` command                                eval/      corpus generator, oracle, red team, harness
classifier/ prompt-injection scorer (heuristic baseline)   tests/     unit, invariant, api, eval, integration
```

## Status

The walking skeleton is complete: ingestion, permission-aware retrieval, revocation, the API, the CLI and the eval.
It has been through a 35-agent audit (149 findings, 131 fixed; [docs/AUDIT.md](docs/AUDIT.md)). Not yet verified:
`docker compose` and CI (developed without Docker, against native Postgres and OpenFGA), queue mode end to end, and
the HNSW path, which needs pgvector ≥ 0.8. Google Drive is designed but stubbed. The LLM path is local-first and needs
no key; Claude is an optional, off-by-default remote provider that sends authorised chunks to a third party, and it has
never been called. Details, known issues and how to resume are in [docs/STATUS.md](docs/STATUS.md); the plan is in
[docs/ROADMAP.md](docs/ROADMAP.md), and researched next steps are in [docs/FUTURE.md](docs/FUTURE.md).

## Builds on Drive_Orchestrator

This project builds on [Drive_Orchestrator](https://github.com/RuchitPahadia/Drive_Orchestrator), a Next.js app
that connects Google Drive over OAuth, encrypts tokens with AES-256-GCM and indexes content into pgvector/HNSW
through a Redis job queue. Need-to-Know RAG ports its patterns to Python and adds what a company knowledge base
needs on top: per-document permissions as a first-class part of retrieval, instead of a per-user filter after the
vector scan. Those patterns are the connector, the queue with retries and backoff, the HNSW schema and tuning, the
embedding service and the token encryption planned for the Drive connector. [docs/REUSE.md](docs/REUSE.md) maps
each file that was reused, what changed and why.
