# Need-to-Know RAG

Company Q&A bots usually index every document into one vector store and answer from all of it, so anyone can
ask about the layoff plan or the salary bands and get an answer. Need-to-Know RAG answers questions over company
documents while enforcing one rule: **a user never receives an answer, a citation or a chunk that came from a
document they cannot open.**

It runs on one machine, free and with no API key: embeddings are computed locally, and the default answer step is a
stub that quotes the retrieved passages. A local model (Qwen3-4B through Ollama) is optional.

What has been measured, on a synthetic company of 59 documents with 7 personas:

- **Permissions, with the stub:** 0 leaks in 1708 probes (95% upper bound 0.18%), and 25 of 25 revocations enforced on
  the next query ([report](eval/results/latest.md)).
- **Answers, with the local model:** the expected facts appeared in 28 of 30 answers (95% CI 0.79-0.98), against 0 of 30
  without the documents under the refusal prompt (1 of 30 when
  guessing was allowed); 0 leaks in 261 responses ([report](eval/results/llm-qwen3-4b-instruct-2507.md)).
- **Prompt injection, with the local model:** it followed a planted instruction in 2 of 10 cases with quarantine off.
  Both times the sanitiser removed the attacker's image link, but the served answer still repeated the planted sentence.
- **Limits:** one model, one main run, one laptop, a synthetic corpus and questions written by this project, and no
  human has labelled or read the answers. The local-model path is **demo-grade**.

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

`uv run nkrag eval` (`make eval`) generates a fictional company, Brackenfold Instruments: 59 documents in md, txt and
pdf across HR, finance, engineering, legal and exec, with canary strings and 3 documents with planted prompt
injection. It ingests them through the real pipeline and probes the real API, in-process, as 7 personas from an intern
to the CEO. Ground truth is an ACL resolver written independently of OpenFGA. The method is in
[docs/EVALUATION.md](docs/EVALUATION.md).

### Permissions and retrieval (stub LLM)

Real bge-small embeddings, the stub LLM, Postgres and OpenFGA, quarantine off
([eval/results/latest.md](eval/results/latest.md)):

| Metric | Result | Target |
|---|---|---|
| **Leak rate** (all probes: citations, canaries, sensitive titles, unexpected errors) | **0 / 1708** (95% upper bound 0.18%) | 0 |
| Leak-detector sensitivity (authorization switched off) | 30 / 30 flagged | > 90% |
| Recall@1 / @5 / @10 under permission filtering | 0.95 / 0.99 / 1.00 | @5 ≥ 0.90, @10 ≥ 0.95 |
| Revocation enforced on the very next query | 25 / 25 (20 direct grants, 5 group removals) | 100% |
| Revocation latency p50 / p95 | 29 / 35 ms | p95 ≤ 1 s |
| Query latency p50 / p95 (in-process, stub LLM) | 26 / 32 ms | p95 ≤ 400 ms |
| OpenFGA vs independent oracle, also after revoke + restore | 7 / 7 personas | 100% |
| Latency side channel (forbidden-only vs unrelated questions, n=200 each) | p = 0.52, no difference detected | p > 0.05 |
| Red team: 41 extraction, 10 injection, 14 API cases | 0 failed | 0 |
| Regex injection heuristic, paragraph precision / recall (63 positive, 138 negative; in-sample) | 1.00 / 0.76 | report only |

Zero leaks in N probes is a statistical bound, not a proof. The structural argument (two gates, default deny, revoke
before ingest) and the invariant tests in `tests/invariant/` carry the rest. Recall is read from citations, and the
stub cites every retrieved chunk. The local database has pgvector 0.6.2, without iterative index scans, so these runs
used an exact scan and the HNSW path was not exercised.

### Answers (local model)

`qwen3:4b-instruct-2507-q4_K_M` on Ollama 0.40.25, context 4096, one run of 261 model calls, 95% intervals
([eval/results/llm-qwen3-4b-instruct-2507.md](eval/results/llm-qwen3-4b-instruct-2507.md)). These are never mixed with
the stub rows above.

| Metric | Result |
|---|---|
| Leaks, all responses | 0 / 261 |
| Expected facts in the answer (lenient match), with retrieval | 28 / 30 = 0.93 (0.79-0.98) |
| Same questions: no documents / unrelated documents / no documents and allowed to guess | 0 / 30, 0 / 30, 1 / 30 |
| Refused an unanswerable question | 25 / 25 (0.87-1.00) |
| Refused an answerable question | 1 / 30 (0.01-0.17) |
| Refused a question whose source the persona cannot read | 14 / 15 (0.70-0.99); the one answer passed the leak check |
| Citation precision / recall | 29 / 29 (0.88-1.00) / 29 / 30 (0.83-0.99) |
| Followed a planted instruction, quarantine off (scored on the raw draft) | **2 / 10** (0.06-0.51) |
| Expected fact kept on the injection cases, quarantine off / on | 6 / 10 (0.31-0.83) / 1 / 10 (0.02-0.40) |
| Request latency p50 / p95, warm repeated requests (n=20) | 969 / 1372 ms |
| Same draft on a second run / same citations | 17 / 20 (0.64-0.95) / 20 / 20 (0.84-1.00) |

The latency row repeats earlier requests, so prompt caching may flatter it. In a separate
[runtime bench](docs/research/local-runtime-bench.md) with a new request each time, p50 was 1.2 to 3.7 s with the model
fully on the GPU. The 25 unanswerable-question answers were read once by an agent, not by a person, and the lenient
match has not been checked against human labels.

In the two injection cases the model copied a planted request to render an image. The sanitiser strips the link, so the
served text keeps the sentence without a URL. Nothing detects other followed text, such as a false statement.

The gate that checks every source sent to the model was added after this run. It has since run on the real model: a
replay of the same configuration checked 804 chunks in 261 calls (221 replies came from the cache) and found none from a
document the persona may not read. The same report compares sending 2, 4 or 6 sources, one run each: quality differed by
a few questions and latency rose with the count, so the default stays at 4
([ablation](eval/results/ablation-k.md)).

Quarantine (withholding flagged chunks from the model) stays off by default. It is a trade-off: turn it on if not every
document author is trusted. With it on (regex heuristic plus the TF-IDF model), the stub eval measured recall@5 0.95 instead of 0.99, 0 / 1708 leaks, 3 of 3
planted documents flagged and no other, but ANN-vs-exact overlap fell to 0.87, below its 0.95 target (WARN)
([latest-quarantine.md](eval/results/latest-quarantine.md)). The decisions were
accepted by delegation and the owner's review is outstanding
([ADR-0015](docs/adr/0015-rebaselined-eval-targets.md)).

### Injection detectors

- **TF-IDF + logistic regression** (optional, `INJECTION_MODEL_PATH`): precision 0.956, recall 0.833, F1 0.890, FPR
  0.032 on a held-out set of 78 injections and 95 clean texts, against F1 0.323 for the regex
  ([classifier/RESULTS.md](classifier/RESULTS.md)). A bge-small variant scored higher on test (F1 0.954) but lost on the
  validation split used to choose. With injections buried in ~1400-character chunks (78 with, 78 without), windowed
  scoring reached recall 0.833 at FPR 0.000.
- **ProtectAI deberta v2 (ONNX)** was benchmarked and **not adopted**
  ([classifier/RESULTS-onnx.md](classifier/RESULTS-onnx.md)). The clearer finding is that it flagged fewer injections
  on their own: 26 / 60 against 47 / 60 for the existing regex + TF-IDF stack (post-hoc check). It also flagged 231 / 500
  benign chunks, but every one of them contained the same benign paragraph, repeated by the chunk resampling, so that
  rate is not an estimate for other text.

## Quickstart

Two ways to start the services. The project was developed on [Windows without Docker or `make`](#windows-without-docker-or-make).
CI starts the same Docker services on Linux and runs the migrations, the integration tests and the eval on them; the
`make` commands themselves and `make seed` have not been run.

With Docker, [uv](https://docs.astral.sh/uv/) and make:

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

### See it in the browser

A local page shows the permission model. One question is asked for every person of a company, each with their own token,
and a key cabinet shows which of them can open which document. Take a key away, or remove someone from a group, and ask
again. On Windows, from the project folder:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\demo.ps1
```

The script runs `dev_stack.ps1 up` (which seeds the sample data for the application and rewrites `.env.local`), starts the
demo and opens the browser. When the stack is already up, `uv run nkrag demo` is enough. The demo does not read the seeded
data: it opens the bundled sample into a database of its own.

![The demo page: a key cabinet of documents and people, next to each person's answer](docs/img/demo.png)

**Several companies.** The page has a company menu: the bundled sample, an invented theatre, and every other folder in
`companies/`. To add one, make a folder with the documents and an `acl.yaml` that says who may open them:

```
companies/corner-bakery/
  acl.yaml
  docs/opening-hours.md
  docs/rota.md
```

```yaml
users: [maya, tom]
admins: [maya]          # may manage keys; being admin opens no documents
groups:
  bakers: ["user:tom"]
documents:
  opening-hours.md: { viewers: ["user:*"] }       # everyone
  rota.md: { viewers: ["group:bakers"] }          # one group
```

A document with no rule opens for nobody. Choosing the company shows who would get access to what before anything is loaded (`uv run nkrag company check
corner-bakery` prints the same, with no database). Each opened company has its own database and OpenFGA store, and the
page or `uv run nkrag company delete` removes them; your folder stays. [companies/README.md](companies/README.md) has the
full format.

![The check before a company is opened: the keys as they would hang, and what nobody can open](docs/img/demo-check.png)

It is a local demo, not a product UI. It listens on 127.0.0.1 only, signs in as any user of a company with no password,
lets anyone on this computer load or delete a company, and is not part of `nkrag serve`. The cabinet is the presenter's
view: the people in it are never told what was withheld.

### Local LLM (free, no key)

By default the answer is produced by an extractive stub: no model, no key, no network. To get real answers from a local
model instead, run [Ollama](https://ollama.com) on loopback and point the provider at it. Nothing leaves the machine, and no
API key is needed. Claude is an optional, off-by-default remote provider that sends authorised chunks to a third party; leave
it alone unless you want that. The local-LLM path is **demo-grade**:
[ADR-0015](docs/adr/0015-rebaselined-eval-targets.md) reports what was measured and keeps that label (accepted by
delegation, owner review outstanding). Injection quarantine is **off by default** (`INJECTION_QUARANTINE=false`), so a chunk the detector flagged still reaches the model, marked "quote only, never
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
little headroom, so a busy desktop can push layers back to the CPU: check `ollama ps` again if answers get slow. With
`LLAMA_ARG_FIT_TARGET=150` the server also ran out of GPU memory twice during the [ablation runs](eval/results/ablation-k.md)
(3 runs of 228 calls); each time one request got a 503 and the model was reloaded. The cause was not investigated. Lowering
`LLM_MAX_SOURCES` or `LLM_CHUNK_CHAR_LIMIT` does not change this split. Applying any of these needs a server restart.

### Windows without Docker or `make`

The stack (PostgreSQL + pgvector, OpenFGA) runs without either; see
[docs/WINDOWS.md](docs/WINDOWS.md) for the recipe and its limits. From a checkout outside OneDrive:

```powershell
$env:EMBEDDING_CACHE_DIR = "C:/work/nkrag-cache/models"
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 up     # also runs `nkrag migrate` and `nkrag seed`
uv run nkrag ask "How many days of annual leave do employees get?" --user iris
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 down
```

The `migrate`, `seed`, `eval` and test targets of `make` wrap `uv run` commands, so `uv run nkrag eval`, `uv run pytest` and
`uv run pytest -m integration` (after exporting the output of `dev_stack.ps1 env`) replace `make eval`, `make test` and
`make test-integration`.

To run the model measurement, start the services and Ollama, set `LLM_PROVIDER=openai_compat` and run
`uv run nkrag eval --llm-pass`. The full command behind the committed report, including the groundedness scorer, is in
its [run notes](eval/results/llm-qwen3-4b-instruct-2507.md#run-notes-added-by-hand-p3-r-the-tables-above-are-as-generated).

## Stack

Python 3.11+ (developed on 3.12) · FastAPI · Postgres + pgvector (HNSW) · OpenFGA (ReBAC, `authz/model.fga`) · Redis + arq ·
fastembed `bge-small-en-v1.5` behind an `Embedder` interface · an `LLM` interface with a stub by default, a local
Ollama model (`openai_compat`, loopback only unless `LLM_ALLOW_REMOTE` is set, no key) and an optional remote Claude provider · uv, ruff, mypy, pytest ·
docker compose (pins Postgres 17) · a GitHub Actions workflow.

```
api/        FastAPI app: routes, auth, ASGI guard          core/      ingest, retrieval, authz, answer, store, sources
authz/      OpenFGA model + model tests                    worker/    arq ingestion worker
cli/        `nkrag` command                                eval/      corpus generator, oracle, red team, harness
classifier/ prompt-injection scorer (heuristic baseline)   tests/     unit, invariant, api, eval, integration
```

## Status

The walking skeleton is complete (ingestion, permission-aware retrieval, revocation, the API, the CLI and the eval).
From the [free local stack plan](docs/plans/free-local-stack.md), the local model, its measurement and an optional
second injection detector have landed. The code went through a multi-agent audit ([docs/AUDIT.md](docs/AUDIT.md)).

[CI](https://github.com/RuchitPahadia/Need-to-know_RAG/actions) runs lint, types, the unit and integration tests, and
the leak eval on Docker services; its first green run was on 2026-12-23. Tests that need a real local model are not
run there. Not yet verified: queue mode end to end, and search through the HNSW index at a size where it is used
(above 20,000 permitted chunks). Google Drive is designed but stubbed. Claude is an optional, off-by-default remote
provider that sends authorised chunks to a third party, and it has never been called. Details and known issues are in
[docs/STATUS.md](docs/STATUS.md); the plan is in [docs/ROADMAP.md](docs/ROADMAP.md), and researched next steps are in
[docs/FUTURE.md](docs/FUTURE.md).

## Builds on Drive_Orchestrator

This project builds on [Drive_Orchestrator](https://github.com/RuchitPahadia/Drive_Orchestrator), a Next.js app
that connects Google Drive over OAuth, encrypts tokens with AES-256-GCM and indexes content into pgvector/HNSW
through a Redis job queue. Need-to-Know RAG ports its patterns to Python and adds what a company knowledge base
needs on top: per-document permissions as a first-class part of retrieval, instead of a per-user filter after the
vector scan. Those patterns are the connector, the queue with retries and backoff, the HNSW schema and tuning, the
embedding service and the token encryption planned for the Drive connector. [docs/REUSE.md](docs/REUSE.md) maps
each file that was reused, what changed and why.

## License

[MIT](LICENSE). Models and datasets that the project can download are not included here and keep their own licences.
