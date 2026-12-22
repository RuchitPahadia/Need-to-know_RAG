# Windows without Docker

This is the verified recipe for running the full dev stack (PostgreSQL + pgvector, OpenFGA) on Windows 11 without Docker, as
decided in ADR-0013 (D19) and `docs/plans/free-local-stack.md` (section 11). Everything here was run on a Windows 11 machine
with 7.7 GB of RAM, Windows PowerShell 5.1 and uv 0.9. Anything not run is labelled **UNVERIFIED** and is documentation only:
no script in this repository downloads or loads it.

The stack is a **stand-in**, not the Docker stack: PostgreSQL 16.2 with pgvector 0.6.2 instead of PostgreSQL 17 with
pgvector 1.0.0, OpenFGA in memory mode instead of Postgres-backed, no Redis.

## Quick start

```powershell
# from the repository root; EMBEDDING_CACHE_DIR must not be inside OneDrive (see "OneDrive" below)
$env:EMBEDDING_CACHE_DIR = "C:/work/nkrag-cache/models"
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 up      # first run downloads about 25 MB
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 status
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 env      # prints what the stack expects
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 down
```

| Command | What it does |
|---|---|
| `up` | Downloads and hash-checks OpenFGA and `fga`, builds a venv with the hash-pinned pgserver wheel, starts both services, waits for health, asserts every spawned process listens on loopback only, writes the keys it owns to `<repo>\.env.local`, runs `nkrag migrate` then `nkrag seed`. Idempotent: running it again reuses what is healthy. |
| `down` | Stops only the processes `up` recorded (clean `pg_ctl stop -m fast` first, `taskkill /T /F` as the fallback), removes a stale `postmaster.pid`, then checks ports 51337, 8080 and 8081 are free. A port held by a process the script did not start is reported and left alone. |
| `status` | Health of both services, every listening socket of the recorded processes, working-set memory. Exit code 1 if anything is unhealthy or a socket is not loopback. |
| `env` | Prints `DATABASE_URL`, `OPENFGA_API_URL`, `INGEST_MODE=inline`, `EMBEDDING_CACHE_DIR`. |

`up` rewrites only these keys in `<repo>\.env.local`: `DATABASE_URL`, `OPENFGA_API_URL`, `INGEST_MODE`,
`EMBEDDING_CACHE_DIR`. `nkrag seed` adds `OPENFGA_STORE_ID` and `OPENFGA_AUTHORIZATION_MODEL_ID`. It never writes `LLM_*`,
`INJECTION_*` or `ANTHROPIC_*` keys. The file belongs to whichever checkout the script lives in; the primary checkout's file is
never touched from a worktree.

The integration tests read `os.environ`, not `.env.local`: export the output of `env` first (PowerShell:
`dev_stack.ps1 env | ForEach-Object { $k,$v = $_ -split '=',2; Set-Item "env:$k" $v }`), then `uv run pytest -m integration`.
With that, all 11 integration tests passed against this stand-in (14 s).

State lives in `%LOCALAPPDATA%\nkrag-devstack` (override with `DEVSTACK_DIR`): `bin\` (OpenFGA, fga), `downloads\`,
`pgvenv\`, `pgdata\` (persists across `down`), `run\` (pidfiles), `logs\`. OpenFGA's in-memory store is lost on every restart;
`up` re-creates it through `nkrag seed`, so the sequence is idempotent.

## What is pinned and how it is checked

| Input | Pin | Check |
|---|---|---|
| OpenFGA v1.23.1 `openfga_1.23.1_windows_amd64.tar.gz` | sha256 `ade654c40bb75d7ba9b23aec1de9735270c77bb623f3d011187aca55a599bd04` | hard-coded in `dev_stack.ps1`, also compared with the line in the release `checksums.txt`; either mismatch aborts before extraction |
| `fga` CLI 0.9.0 `fga_0.9.0_windows_amd64.tar.gz` | sha256 `730a6e3aa1999fbd1d58aa5a59bfa9332285c6c597231c6cd8963c4c45f9be2c` | same |
| pgserver 0.1.4, `pgserver-0.1.4-cp312-cp312-win_amd64.whl` | sha256 `406e9355334e40754160a33d93f18a848720a38cd0b68da50be2ea272c89ed2d` | `uv pip install --no-deps --require-hashes` into a dedicated venv under `DEVSTACK_DIR` (Python 3.12, the newest pgserver wheel); pgserver is **not** in `pyproject.toml` or `uv.lock` |

How the values were obtained (2026-12-22): the archive hashes agree across three sources, the GitHub release asset `digest`
field, the release `checksums.txt`, and `sha256sum` of the downloaded file. The checksum files themselves are signed
(`checksums.txt.sig`/`.pem`, keyless); the script does not verify the signatures, so the hard-coded values are the trust anchor
and a person should still compare them with the release page once (plan section 16 (e)). These are unverified native binaries
from a single publisher; the pins stop silent change, not a malicious release.

pgserver 0.1.4 bundles PostgreSQL 16.2 (`postgres --version`) and pgvector 0.6.2 (`vector.control` `default_version`, and
`SELECT extversion FROM pg_extension`). Only its bundled binaries are used.

## How the Postgres stand-in is bound

`pgserver.get_server()` on Windows picks a random free port, passes `-h 127.0.0.1`, forces `--auth=trust` and ties the server to
the calling Python process. `scripts/pg_standin.py` therefore uses pgserver only as a source of binaries and runs them itself:

- `initdb -U nkrag --auth=scram-sha-256` with a throw-away password file; password `nkrag`, the same local default as
  `infra/docker-compose.yml`. It is not a secret: any process of any local user can reach a loopback port. The point of loopback
  binding is that nothing off the machine can.
- `postgres.exe -h 127.0.0.1 -p 51337 -c listen_addresses=127.0.0.1`. Verified with `Get-NetTCPConnection -State Listen`: the
  postmaster listens only on `127.0.0.1:51337` (nothing on `::1`, nothing on `0.0.0.0`).
- It creates database `nkrag` and `CREATE EXTENSION vector`. `nkrag_eval` is created by the eval harness.
- It writes its own PID and the postmaster PID to `run\pg_standin.json` (`dev_stack.ps1` also records the venv `python.exe`
  launcher, which starts the real interpreter, in `run\stack.json`), and shuts the server down cleanly when
  `run\pg_standin.stop` appears (or on Ctrl-C, Ctrl-Break, SIGTERM).

## OpenFGA flags (all confirmed against `openfga.exe run --help` of v1.23.1)

```
openfga.exe run --datastore-engine memory --listObjects-max-results 5000 --listObjects-deadline 3s
  --check-query-cache-enabled=false --http-addr 127.0.0.1:8080 --grpc-addr 127.0.0.1:8081
  --playground-enabled=false --metrics-enabled=false --metrics-addr 127.0.0.1:2112 --profiler-enabled=false
```

The defaults of `--http-addr` and `--grpc-addr` are `0.0.0.0`, and the Prometheus metrics server defaults to **on** at
`0.0.0.0:2112`; the script disables it and binds it to loopback as well. Measured listeners of the OpenFGA process: only
`127.0.0.1:8080` and `127.0.0.1:8081`. The query-cache and deadline flags match `infra/docker-compose.yml`
(no permission caching, THREAT_MODEL T2/T8).

## OneDrive

The repository lives under OneDrive on the author's machine, which is hostile to databases and model caches (sync locks,
partial uploads, a live data directory copied mid-write). `dev_stack.ps1` refuses any `DEVSTACK_DIR`, data dir or
`EMBEDDING_CACHE_DIR` whose resolved path is inside OneDrive (a `\OneDrive...\` segment, which also covers
`OneDrive - <org>`, or one of the `%OneDrive%`, `%OneDriveConsumer%`, `%OneDriveCommercial%` roots); `pg_standin.py` re-checks
`DEVSTACK_DIR` and the data dir with the same rule, before it creates or opens anything, in case it is run directly.
`EMBEDDING_CACHE_DIR` defaults to `.cache/models` under the repository, so running from a checkout inside OneDrive without
setting it fails with that message by design. Run lanes from `C:/work/nkrag-wt/<lane>` and keep model caches in
`C:/work/nkrag-cache`.

## Local model servers (documented only, nothing here starts them)

- Never set `OLLAMA_HOST=0.0.0.0`; the default is `127.0.0.1:11434`. Set `OLLAMA_NO_CLOUD=1` so `-cloud` models cannot relay
  prompts off the box through the local endpoint. Confirmed on Ollama 0.40.25: the server logs `Ollama cloud disabled: true`
  and `-cloud` tags answer HTTP 403.
- `llama-server` must be started with `--host 127.0.0.1`.

### Fitting the model on a 4 GB GPU

Measured with `qwen3:4b-instruct-2507-q4_K_M` on Ollama 0.40.25 and a 4096 MiB GPU
(`docs/research/local-runtime-bench.md` section 3). With default settings Ollama keeps 1024 MiB of VRAM free and runs part of
the model on the CPU (`34%/66% CPU/GPU` at a 4096 context), which made decoding 4 to 5 times slower. Set one row of these in the
**Ollama server's** environment, with `OLLAMA_CONTEXT_LENGTH` set to the row's context:

| Context | Server variables | VRAM left free |
|---|---|---|
| 4096 | `LLAMA_ARG_FIT_TARGET=150` | about 450 MiB |
| 4096 (more headroom) | `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `LLAMA_ARG_FIT_TARGET=300` | about 700 MiB |
| 8192 | `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `LLAMA_ARG_FIT_TARGET=150` | about 400 MiB |

The first row is tight: in the [k ablation](../eval/results/ablation-k.md) (3 runs of 228 calls) the server ran out of GPU
memory twice, and each time one request got a 503 before the model was reloaded. The cause was not investigated, and the
other two rows were not used in those runs.

Flash attention with a `q8_0` KV cache does not reach 100% GPU without the fit target. To start a server from a PowerShell
window with these settings only for that process (quit Ollama in the tray first, or the port is taken):

```powershell
$env:OLLAMA_CONTEXT_LENGTH = "4096"
$env:OLLAMA_NO_CLOUD = "1"
$env:LLAMA_ARG_FIT_TARGET = "150"
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve
```

The tray app reads the user environment instead: after changing a variable there, quit it and start it again.

**Confirm the result**: ask one question, then run `ollama ps` in another window. `PROCESSOR` must say `100% GPU` and `CONTEXT`
the length you set. These settings assume an otherwise mostly idle GPU: with only 400 to 700 MiB free, a browser or video can
force part of the model back to the CPU on the next load, or make an allocation fail.

## Limits of the stand-in

- pgvector 0.6.2 has **no iterative index scan** (`core/store_pg.py` logs `iterative_scan: false` and then forces every
  permission-filtered search onto the exact path). The eval's M3 (filtered recall) is therefore trivially 1.00 here, and the
  filtered HNSW branch with iterative scans is never taken. HNSW indexes themselves exist in 0.6.2 and
  `test_exact_and_hnsw_paths_agree` passes, but because `iterative_scan` is false both of its stores run the exact path, so
  that test does not exercise HNSW on this stack. The Docker stack (pgvector 1.0.0) is the only place that path can be checked.
- PostgreSQL 16.2, not 17; OpenFGA in memory mode, not Postgres-backed. The Docker compose file, GitHub Actions and Redis
  queue mode (`INGEST_MODE=queue`, arq worker) are **UNVERIFIED** on Windows; the stand-in runs `INGEST_MODE=inline`.
- Redis is skipped. Nothing in `up` starts it.

## UNVERIFIED alternatives (documentation only)

None of these was downloaded, installed or loaded into Postgres by any lane.

- **PostgreSQL 17 from the EDB installer or zip.** Closer to the Docker stack, but pgvector has no official Windows binary: the
  official route is building from source with `nmake` (needs PostgreSQL 17.3 or newer for the current pgvector release). Not run.
- **Unofficial pgvector prebuilt zip (`andreiramani/pgvector_pgsql_windows`): NOT RECOMMENDED, DO NOT USE.** It is native code
  loaded into the Postgres server process with no verified checksum. Build pgvector from source instead (official `nmake`
  build, needs PostgreSQL 17.3 or newer).
- **Memurai Developer** (Redis-compatible, Windows). Developer edition only (restarts about every 10 days, 50% RAM cap). Not
  run; needed only for queue mode.
- **Garnet** (MIT licence, Redis-compatible). No streams (`XADD`), and arq compatibility was never run. Not run.

## Troubleshooting

- `port N ... is already in use by <process>`: the script only starts what it recorded and never stops other processes. Stop
  the owner yourself, or, if it is an earlier stack, run `down`.
- `status` shows "postgres: not running" but `pgdata\postmaster.pid` exists: the server crashed or was killed. `down` removes
  the stale file (it checks the recorded PID is not a live `postgres` process); `up` then recovers through normal Postgres
  crash recovery.
- Logs: `logs\openfga.log`, `logs\pg_standin.log`, `logs\postgres.log` under `DEVSTACK_DIR`.
- The script needs Windows PowerShell 5.1 or newer, `uv`, and network access on the first `up` only (GitHub releases, PyPI,
  and Hugging Face for the embedding model if `EMBEDDING_CACHE_DIR` is empty).

## Measurements

Real runs of `dev_stack.ps1` on the development machine (Windows 11, 7.7 GB RAM, Windows PowerShell 5.1, uv 0.9.30), 2026-12-22.
Nothing else heavy was running. These are single runs, not averages.

| Step | Measured |
|---|---|
| `up`, cold (empty `DEVSTACK_DIR`: download and hash-check two archives, create the venv and install the wheel, initdb, start, `nkrag migrate`, `nkrag seed` of 8 sample documents; embedding model and uv cache already present) | 26 s |
| `up`, warm (everything installed, `pgdata` exists, services stopped) | 8-9 s |
| `up` when already running (idempotent: health check, migrate, seed finds 8 documents unchanged) | 5-8 s |
| `down` (OpenFGA killed, Postgres `pg_ctl stop -m fast`, ports verified free) | 5-9 s |
| First `seed` on a machine whose `EMBEDDING_CACHE_DIR` was empty | about 8 s extra for the Hugging Face download of `Qdrant/bge-small-en-v1.5-onnx-Q` |
| Memory right after `up` (idle): `openfga.exe` | 36 MB working set (65 MB private) |
| `postgres.exe` (postmaster plus 5 helper processes) | 60 MB working set summed (13 MB private summed; working sets double-count shared buffers) |
| supervisor `python.exe` (launcher plus interpreter) | 4 MB and 13 MB working set |
| Total for the whole stack | about 110 MB working set, below the 0.25 GB the plan budgets |

Listening sockets of every spawned process (`Get-NetTCPConnection -State Listen`, owning PIDs from `run\stack.json`):
`postgres 127.0.0.1:51337`, `openfga 127.0.0.1:8081`, `openfga 127.0.0.1:8080`, and nothing else (no `::1`, no `0.0.0.0`, no 2112,
3000, 3001). After `down`: no listener on 51337, 8080 or 8081, no `postgres`/`openfga` process, no `postmaster.pid`.

Other checks run while writing this page:

- `fga model test --tests authz/model.fga.yaml` with `fga` 0.9.0: tests 7/7, checks 27/27, ListObjects 4/4.
- `uv run pytest -m integration` with the exported `env` output: 11 passed.
- Crash recovery: killing the supervisor and the postmaster left `postmaster.pid`; `status` reported "postgres: not running",
  `down` removed the stale file and freed the ports, the next `up` recovered in 9 s.
- Refusals: a `DEVSTACK_DIR` under `C:\Users\<user>\OneDrive\...` and under `OneDrive - <org>`, and an `EMBEDDING_CACHE_DIR`
  under OneDrive, all abort before anything is created or downloaded.
- Integrity: appending one byte to the cached OpenFGA archive aborts with a SHA256 mismatch and nothing is extracted; a
  `checksums.txt` whose line disagrees with the hard-coded value aborts the same way.
- A foreign process on port 8080 makes `up` abort with the owner named; the process was not touched and no service was started.
- Piping the output (`dev_stack.ps1 up | Select-String ...`) returns when `up` finishes: the daemons are started without
  inheriting the caller's output handles.

