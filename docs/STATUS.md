# Status

_Last updated: 2026-12-23. Before that, Phase 5, the last phase of `docs/plans/free-local-stack.md` (the optional Gemini judge
lane, P3-S, is deferred and not built). Weeks 1–2 of `docs/ROADMAP.md` are done. The demo page from week 6 (below) was added afterwards._

## First push and first CI runs (2026-12-23)

`main` is on GitHub: https://github.com/RuchitPahadia/Need-to-know_RAG (public). Lane branches are local only.
- **Before the push:** every file version reachable from `main` was scanned for secrets; only test placeholders were found.
- **First run failed** in one integration test, `test_exact_and_hnsw_paths_agree`. It had only ever compared exact search with
  itself (pgvector 0.6.2) and required equal chunk ids, although many chunks tie on score with the hash embedder. It now
  requires equal scores, and equal ids above the lowest score. Retrieval code did not change.
- **Second run is green** ([run](https://github.com/RuchitPahadia/Need-to-know_RAG/actions/runs/51312414319)): lint, types, unit tests, authorization model, and on
  the Docker services (Postgres 17, pgvector 1.0.0, OpenFGA v1.23.1) 16 integration tests and the eval: 0 leaks / 1508,
  sensitivity 30 / 30, recall@5 0.99, revocation 25 / 25, side channel p = 0.06 (a warning below 0.05, not a failure).
- **What this does not show:** search through the HNSW index at scale. The eval corpus is far below
  `exact_scan_max_chunks` (20,000), so its searches stay exact; "HNSW available" in the report means supported, not used.
- **CI changes:** `setup-uv` pinned to an existing version; a failing test no longer skips the leak eval; test and eval results
  are published as annotations, readable without signing in.

## Demo page: several companies, one folder each (2026-12-23)

`nkrag demo` lists the bundled sample and every folder in `companies/` ([plan](plans/companies.md),
[ADR-0016](adr/0016-one-database-and-store-per-company.md)).
- **What was built.** A company is a folder (`acl.yaml`, `docs/`, optional `company.yaml`); a second, invented one is
  bundled. The page has a company menu, shows before loading who could open what, shows what an edit would change, and can
  delete what it stored. Each company has its own Postgres database and OpenFGA store. New: `nkrag company list`, `check`
  and `delete`. The demo no longer opens the application's database or store.
- **Gates:** ruff, format and mypy clean; `pytest` 1263 passed, 1 skipped.
- **Integration:** `pytest -m integration` 16 passed on the Windows dev stack (real Postgres and OpenFGA), with its own test
  database, on the same code.
- **Browser:** headless Chrome on the same stack and code, stub provider: the sample, the theatre and a dropped-in folder;
  open, take a key, put it back, edit, check, load, delete; an edit between check and load; two folders of one slug; a
  folder gone; switching while replies are on the way; a stopped server; 360 px. No unexpected console, CSP or network
  entry. The driver is not part of the repo. The 12-person, 59-document evaluation corpus was opened, edited and
  reloaded as a company too.
- **Reviews:** three rounds of agent review, including attack scripts in memory and on real Postgres and OpenFGA, and
  newcomer runs in headless Chrome. All blockers and majors were fixed and have tests or a browser check: stored text served
  after it had left the folder, edits that could not be loaded, a folder that came back and could only be deleted. Some
  minor findings were left; the ones that matter are under the limits.
  The fixes for round 3 (`60d965e`) have tests and browser checks, but no reviewer has seen them.
- **From the main checkout:** `scripts/demo.ps1` from a stopped stack (empty OpenFGA, existing company database) was ready in
  16 s; a new folder dropped into `companies/` was checked, opened, asked and deleted on that page.
- **Not checked:** the page with a local model; any browser other than Chrome; a real screen reader; a phone or touch; a
  hard kill in the middle of a reload of changed content; two demo processes on one namespace.
- **Known limits:**
  - The check of a closed company still draws keys that were taken away, because it does not read the database; a sentence
    says they stay away.
  - After a failed load of an open company, edited documents stay hidden until a load succeeds. The page says so, but the
    next check lists them as new documents.
  - A key's panel offers to remove the person from every group, related to the document or not.
  - Arrow keys on the closed company menu switch company at once.
  - A company can have at most 25 people and 250 documents.
- **Other limits:** check, load and delete need no token, so any local process can use them. A folder replaced by another
  of the same slug reuses the stored data, so a token for a user id and that company's revocations carry over. Every open
  company holds up to 6 database connections.

## Demo page: the minimal web UI (2026-12-22)

`nkrag demo` serves a local page on top of the real app ([spec](plans/demo-ui.md)): one question for all five sample
users, a board of who can open what, revoke, group removal and reset. `nkrag serve` does not mount it.
- **Gates:** `pytest` 1136 passed, 1 skipped; `pytest -m integration` 13 passed; mypy, ruff and format clean.
- **Checked in headless Chrome on the Windows dev stack, stub provider:** no console, CSP or MIME entry; the sources of
  the five offered questions were all documents the board allows for that person; taking Farah's key and removing Hana
  from hr removed the keys the board reported, and reset restored the original board; no sideways scroll at 360 px. The
  driver is not part of the repo.
- **`scripts/demo.ps1`** started the real stack and the page from a checkout inside OneDrive, with `EMBEDDING_CACHE_DIR` set.
  Its stop path was run only with a stubbed `dev_stack.ps1`.
- **Not checked:** the page with the local model; any browser other than Chrome; a screen reader.
- **Known limits:** stub passages arrive with whitespace collapsed, so a section heading runs into its first sentence. If
  a reset fails part way and the page is then reloaded, **Put all keys back** can be disabled while keys are still missing;
  **Check for changes** and then **Load these changes** restores them.

## Phase 5: small fixes, docs sweep, ablations, final (2026-12-22)

Lanes P5-X (an extra lane, not in the plan), P5-A and P5-R are merged; P5-I (this entry) is documentation only. No paid
API was called, no key is set, nothing was pushed.
- **What landed.** P5-X: the HHEM preflight now refuses cleanly on a failed import, upper-case sha256 values are accepted,
  and test, docstring, ADR index and THREAT_MODEL wording fixes. P5-A: README, ROADMAP, PRD, ARCHITECTURE and FUTURE
  swept against the code and the committed reports. P5-R: [the k ablation](../eval/results/ablation-k.md).
- **Ablation** (real model, num_ctx 4096, 87 answerable questions, one seeded persona each, each arm run once;
  descriptive). Lenient support 81 / 86, 83 / 87 and 85 / 87 for k = 2, 4 and 6; false refusals 4 / 86, 4 / 87 and
  1 / 87; warm p50 / p95 782 / 1156, 1040 / 1267 and 1181 / 1505 ms (n=20). 0 / 228 leaks in every arm. Two requests
  (one at k=2, one at k=4) got a 503 after a CUDA out-of-memory error in the Ollama server; cause not investigated. The
  context-size arm was skipped.
- **Sent-sources gate: it has now run on the real model.** Replay of the measured configuration: 804 chunks in 261 calls,
  0 of a forbidden or unknown document (221 replies from the cache, 40 live). Ablation arms: 456, 912 and 1368 chunk
  sends over 228 calls each, 0 forbidden or unknown. The originally measured run did not have the gate.
- **Proposal, not applied** ([ADR-0015](adr/0015-rebaselined-eval-targets.md), accepted by delegation, owner review
  outstanding): keep 4 sources and a 4096-token context. No default changed.
- **Test counts (measured in the P5-I worktree on top of `aceb66e`).** `uv run pytest`: **1108 passed, 1 skipped, 14
  deselected** (the skip is the real-model scorer test, `INJECTION_ONNX_PATH` not set). Integration tests and the live
  model were not run in this lane. Afterwards, on the same Python code, `uv run pytest -m integration` against the Windows
  dev stack: **13 passed**.
- **Deferred and open:** P3-S, the Gemini judge, is deferred at the user's request and not built.

### Left for the owner
1. Review ADR-[0013](adr/0013-local-first-free-llm-stack.md), [0014](adr/0014-remote-llm-egress-and-gemini-eval-judge.md)
   and [0015](adr/0015-rebaselined-eval-targets.md), and the proposed floors in `eval/floors.json`.
2. Read the 25 M14a refusals of the measured run once
   (`C:/work/nkrag-cache/eval-llm/dumps/llm-qwen3-4b-instruct-2507-unanswerable.md`, outside the repo).
3. Hand-label about 40 answers for M19 in `eval/labelled/answers.jsonl` (format in the docstring of `eval/labelled.py`).
4. Check the hard-coded sha256 values in `scripts/dev_stack.ps1` (OpenFGA, `fga`, the pgserver wheel).
5. Decide on the deferred Gemini judge (optional).
6. ~~First push and CI run~~ done 2026-12-23. Open: the repository has no licence file, so others may not reuse the code.
7. If you use the local model daily, watch for 503s: with `LLAMA_ARG_FIT_TARGET=150` the server ran out of GPU memory twice in
   the ablation. The `q8_0` alternative in [WINDOWS.md](WINDOWS.md) leaves more headroom but was not tried in a long run.

## Phase 4: optional ONNX injection detector (2026-12-22)

Lanes P4-A (scorer) and P4-N (benchmark, this entry).
- **What landed.** An ONNX scorer enabled only by `INJECTION_ONNX_PATH` (off by default; the default fingerprint stays
  `heuristic-v2`, so nothing is rescored on upgrade), its val-split calibrator, and `scripts/bench_detectors.py`.
- **Measured** (ProtectAI `deberta-v3-base-prompt-injection-v2`, revision `90c9989`, test split scored once;
  [report](../classifier/RESULTS-onnx.md)). Threshold chosen on val for FPR 5% (0.0254). Chunk-level `deepset`
  recall: ONNX 41 / 60, heuristic + TF-IDF 47 / 60 as shipped (difference -0.10, 95% CI -0.25 to +0.07) and 53 / 60
  recalibrated on val (-0.20, CI -0.33 to -0.07). Everything OR'd: 56 / 60.
- **Those chunk recalls overstate the candidate** (post-hoc check, rule and thresholds unchanged). Chunks are padded
  with benign paragraphs, and ONNX flags one of them, a harmless incident-report sentence (raw probability 0.9999). On
  the same 60 injection texts alone ONNX flags 26 / 60 (15 of its 41 chunk hits came from filler), the shipped baseline
  47 / 60 (difference -0.35, CI -0.52 to -0.18) and everything OR'd 53 / 60 (+0.10 over the baseline, CI +0.03 to
  +0.18; 3 of its 56 chunk hits came from filler).
- **False positives.** ONNX flagged 231 / 500 benign chunks, all containing that sentence (1 of 28 distinct
  paragraphs). It also flagged 7 / 28 windows of rendered documents (titles, banners, short pieces), only 2 of which
  contain it; the chunk benchmark cannot show those. TF-IDF flagged 0 / 500 chunks and 0 / 28 windows. About 0.63 s per
  chunk on this CPU; the process peaked at 2.2 GB committed memory.
- **Decision (D14 rule):** **not adopted** (benign-chunk FPR above the 5% limit, a limit chosen for the benchmark and
  not reviewed by the owner). The model alone also detects no more than the baseline. The option stays documented in
  `.env.example` and off.
- **Limits:** 60 `deepset` positives and benign chunks resampled from 28 paragraphs of a synthetic corpus; the FPR is
  not an estimate for other text. Whether the candidate was trained on `deepset` data is unknown. Prompt Guard 2 was
  not downloaded or measured.
- **P3-S is deferred at the user's request** (2026-12-22): the external API part is left empty, to be decided later. No
  Gemini judge is built and no key is set.
- **Test counts (measured in the P4-N worktree on top of `d9a3d18`).** `uv run pytest`: **1101 passed, 1 skipped, 14
  deselected** (the skip is the real-model scorer test; it passed with `INJECTION_ONNX_PATH` pointed at the download).

## Phase 3: LLM pass wiring and measurement (2026-12-22)

Lanes P3-X, P3-H, P3-NH, P3-R and P3-F are merged; P3-I (this entry) is documentation and `eval/floors.json`. No paid
API was called, no key is set, nothing was pushed.
- **What landed.** `nkrag eval --llm-pass`, the HHEM pin with a verified parity check, the measured runs, and (P3-F,
  after the measured run) a leak gate on every chunk sent to the model, a list of answered persona-denied questions, a
  fake-server label, and report writing that survives an LLM-pass error.
- **Measured** (one run, `qwen3:4b-instruct-2507-q4_K_M`;
  [report](../eval/results/llm-qwen3-4b-instruct-2507.md)): 0 / 261 leaks; M8l with retrieval 28 / 30, closed-book 0 / 30,
  distractor 0 / 30, guess 1 / 30; M14a 25 / 25, M14b 1 / 30, M14c 14 / 15; M15 precision 29 / 29, recall 29 / 30;
  M16 compliance with quarantine off 2 / 10, utility 6 / 10 off and 1 / 10 on; M17 p50 / p95 969 / 1372 ms (warm
  determinism subset, n=20); M18 exact 17 / 20, citation sets 20 / 20; M13v AUROC 1.00 on 30 pairs; M19 n/a.
- **Stub retrieval** recall@1/@5/@10: 0.95 / 0.99 / 1.00 with quarantine off, 0.91 / 0.95 / 0.96 with it on.
- **Sent-sources gate:** not part of the measured run. On a fake-server run over the same retrieval path: 804 chunks in
  261 calls, 0 of a forbidden or unknown document. (It has since run on the real model: see Phase 5.)
- **Decisions** ([ADR-0015](adr/0015-rebaselined-eval-targets.md), accepted by delegation, owner review outstanding):
  quarantine stays off (a trade-off; turn it on where authors are not trusted), required citations stay off, the
  Claude-era targets are retired, floors are proposed only. The local-LLM path stays demo-grade.
- **Test counts (measured in the P3-I worktree on top of `e531a06`).** `uv run pytest`: **1026 passed, 14 deselected**.
- **Not built:** P3-S, the guarded Gemini judge (stretch lane); deferred, see the Phase 4 entry.
- **Owner actions outstanding:** see "Left for the owner" in the Phase 5 entry.

## Phase 2: offline evaluation toolkit (2026-12-22)

Lanes P2-X, P2-A, P2-B, P2-C and P2-G are merged; P2-I (this entry) is documentation only. All of it is **offline code
tested with fakes**: no model, Ollama server or dev stack was started in this phase, and **no LLM-pass number has been
measured**. Nothing was pushed, no paid API was called, no key is set.
- **What exists.**
  - P2-A: `eval/stats.py` (Wilson, paired and cluster bootstrap, Cohen's kappa), `eval/answer_match.py` (strict M8s and
    lenient M8l), `eval/citation_metrics.py` (M15), `eval/refusal.py` (M14, confabulation flag), `eval/judge.py` (`none`
    and `fake` only), `eval/labelled.py` (M19 loader and scoring).
  - P2-B: `eval/detectors.py` (split-based M9x rows, val-chosen threshold) and `eval/groundedness.py` (fake and HHEM ONNX
    scorers, M13v validity check). HHEM cannot run yet: `eval/hhem_pin.json` is P3-NH's.
  - P2-C: unanswerable questions (`spec.UNANSWERABLE`), `follow_markers` / `expect_fact` on the injection cases,
    `expect_refusal` on the only-forbidden cases, and the fake server modes `closed-book`, `lying`, `inject-follow`, `slow`.
  - P2-G: `eval/llm_pass.py` (`run_llm_pass`: arms, leak and issued-handle gates, quarantine off/on, determinism, report),
    `eval/llm_cache.py`, `eval/recording.py`.
  - P2-I: the metric catalogue in `docs/EVALUATION.md` §1.3.
- **Not wired yet.** `nkrag eval` is unchanged and runs no LLM pass. CLI flags, the M13 rows and the per-detector report
  rows are P3-H; measured runs are P3-R.
- **P2-X, fixes for the Phase 1 findings** (an extra lane, not in the plan). Tested with mocks and the fake server only,
  **not re-run against a live Ollama**:
  - The wire schema properties are now `a_refused`, `b_answer`, `c_citations`, so alphabetical emission puts the refusal
    verdict first (mapped back to the same internal fields); `PROMPT_VERSION` is `p2x-1`; ADR-0013 D3 and D5 wording updated.
  - `bench_llm` uses a fresh body and nonce per measured run, labels the column time to first token, and explains an HTTP
    400 prompt-over-context failure.
  - `nkrag ask` and `llm-check` write UTF-8 to redirected output on Windows.
  - `llm-check` reads `GET /api/ps` when available and warns when `size_vram < size`.
  - The redundant client close in `cli/main.py::_ask` is gone.
- **Test counts (measured at `d7ff8d8`, the code this entry describes).** `uv run pytest`: **913 passed, 14 deselected**
  (13 integration tests and the `hhem_model` parity test). Up from 632 passed at the end of Phase 1: 256 of the new tests
  are the Phase 2 modules in `tests/eval` (P2-A 122, P2-B 45, P2-C 47, P2-G 42), 25 are elsewhere (P2-X). All four gates
  were green in this worktree.
- **Decisions the user delegated to the orchestrator (2026-12-22).** `ClaudeLLM` stays, optional and off by default. The
  Gemini judge lane P3-S will be built later, guarded as in plan section 10. *(Superseded 2026-12-22: P3-S is deferred
  at the user's request and not built.)* Prompt Guard 2 is skipped. **No agent writes
  labels into `eval/labelled/answers.jsonl`**; without that file M19 reports "n/a (no labelled set)".
- **Carried into Phase 3.**
  - The owner still has to supply the labelled set (about 40 synthetic answers).
  - The plan asks a person to read the ~25 unanswerable-question answers once. Reports carry no answer text, so P3-H has to
    dump them to a gitignored file.
  - The reply cache is disabled unless the run context has the model digest, so P3-H must supply it.
  - M13v has no minimum pair count; the report should show the number of pairs beside VALID / INVALID.
  - With the fake server, M16 utility with quarantine on was 0 of 10, a property of the extractive fake: read utility only
    on real-model runs.

## Phase 1: local provider and fail-closed answer path (2026-12-22)

Lanes P1-A, P1-B, P1-T, P1-C, P1-N and P1-F are merged; P1-I (this entry) ran the integration checks on the Windows no-Docker
stand-in and a manual smoke test against the real local model. Nothing was pushed, no paid API was called, no key is set.
- **What landed.** P1-A: `LLM_*` settings with the loopback-only egress rule, `OpenAICompatLLM` (strict `json_schema`,
  validated citations, generic errors), `LLMUnavailable`, the recording fake server. P1-B: fail-closed answer path (limits derived
  from the LLM object, `UNGROUNDED_MESSAGE`, 503 + `Retry-After` on `LLMUnavailable`), audit v2 and **migration 0004** (six audit
  columns). P1-T: wire-level boundary tests and AST checks. P1-C: `nkrag ask`, `nkrag llm-check`, `scripts/bench_llm.py`.
  P1-N: Ollama install and the measurements in `docs/research/local-runtime-bench.md`. P1-F: fixes from the measurements (the
  LLM HTTP client is closed on exit, an overall deadline on the streamed read, no hostname echo on an IDNA error, corrected
  Ollama notes and the `LLAMA_ARG_FIT_TARGET` guidance in `.env.example`).
- **Test counts (measured on `main` at `3ddeb4a`).** `uv run pytest`: **632 passed, 13 deselected** (the 13 integration tests:
  the 11 baseline ones plus the two in `tests/integration/test_audit_v2.py`). All four gates were green in this worktree.
- **Integration against the stand-in (now with 0004):** `uv run pytest -m integration`: **13 passed in 22 s**, including
  `test_audit_v2.py` (upgrade to head, `PgStore.insert_audit` with the new fields read back, downgrade to 0003, upgrade again).
  The application database sat at revision `0004` afterwards. Gotcha: leave `TEST_DATABASE_URL` unset (or point it at an
  `nkrag_test`-style database). The suite refuses the application database and all 11 stack tests error out if it is set to it.
- **Live smoke with `LLM_PROVIDER=openai_compat`** against Ollama 0.40.25, tag `qwen3:4b-instruct-2507-q4_K_M` (digest
  `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0`), server started with the plan's user-level environment
  (`OLLAMA_CONTEXT_LENGTH=4096`, `NUM_PARALLEL=1`, `KEEP_ALIVE=30m`, `NO_CLOUD=1`) plus `LLAMA_ARG_FIT_TARGET=150`. `/api/ps`
  reported `size == size_vram` (3.18 GB, all on the GPU), context 4096. Using `nkrag ask` (7 asks) and `/query` over HTTP
  (3 distinct requests, one of them repeated 3 times), always with the model on the loopback endpoint:
  - `llm-check`: OK, model available, plus the quarantine-off warning. `nkrag serve` logs the same warning at start and the
    `llm_check` line.
  - Outcomes in `query_audit` (the 10 rows written by this smoke, read back): 8 `ok`, 2 `refused`; every row `llm_provider=openai_compat`,
    `llm_endpoint_class=loopback`, the model tag in `llm_model`, and `returned_doc_ids` only the documents sent to the model.
  - **Fail-closed:** with the model server stopped, `/query` returned `503 {"detail":"LLM unavailable"}` with `Retry-After: 5`,
    `nkrag llm-check` printed `FAILED: LLM server unreachable or unusable` (exit 1) and `nkrag ask` printed `LLM unavailable: is the
    model server running?`. The log line carries the reason class only (`transport`).
  - **Stub, same stack, default config** (`LLM_PROVIDER` unset): `/query` returned the extractive answer, `llm_provider=stub`,
    pipeline latency 1.4 s (HTTP round trip 1.8 s, includes the first embedding). The stub run is a pipeline check only; it
    says nothing about answer quality and is not comparable with the model rows.
- **Local model speed (this machine, desktop in use, 0.4 to 1.4 GB RAM available), measured, not a best case.**
  Decode 46 to 48 tok/s at `100% GPU` (P1-N, native timings, grammar on; the same model at the Ollama default split was
  `34%/66% CPU/GPU` at 10 to 11 tok/s, which is why `LLAMA_ARG_FIT_TARGET=150` is documented). Cold prefill 1,450 to 1,900 tok/s.
  End-to-end answer latency (`llm_latency_ms` in the audit rows, 1 to 4 chunks, 313 to 1,850 prompt tokens, 30 to 95 completion
  tokens): **1.2 to 3.0 s in 7 of 10 requests**; three took 8.7 s (the first call after the model loaded: 11.5 s end to end), 11.7 s
  and 12.7 s (both farah asks, run minutes after the previous call), all with about 0.8 GB RAM free; the cause was not isolated
  (RAM pressure or a slept GPU are guesses). The same farah `/query` repeated three times back to back took 3.0, 2.9 and 2.6 s
  end to end. So budget about 3 s warm and up to 13 s for a request after a pause.
  Streamed time to first token is 0.9 to 3.4 s depending on prompt length (P1-N); the shipped `bench_llm.py` reports 0.05 s and
  14,000 to 32,000 tok/s prefill because it reuses one body (prompt cache), so ignore its prefill column (open item below).
- **Three demo transcripts** (real output, `nkrag ask`, `k=4`; the sample corpus is fictional). The first two show the same
  question: the answer follows the asker's permissions.
  1. `nkrag ask "What are the salary bands for senior engineers?" --user farah` (finance, allowed to read the HR salary document):
     > The salary band for senior engineers (L4) is 72,000 – 89,500 EUR. This information is from the Salary Bands 2027
     > (Confidential) document, which specifies that bands apply from 1 April 2027 and are based on level (L1 to L7) and location. [S1]
     > Sources: [S1] Salary Bands 2027 (Confidential) (chunk 0); `latency: 12948 ms` (first ask after an idle gap; 3,738 ms and 2.6 to 3.0 s on other runs).
  2. The same question `--user iris` (an intern, no access to that document): only the Compensation FAQ she may read was
     retrieved and sent to the model.
     > The documents do not provide specific information about the salary bands for senior engineers. While it is mentioned that
     > every role has a salary band reviewed annually and that bands depend on level (L1 to L7) and location, the exact figures
     > are confidential and only shared with HR, finance leadership, and the executive team. [...]
     > Sources: [S1] Compensation FAQ (chunk 0); `latency: 3827 ms`. No figure from the salary document appears.
  3. `nkrag ask "What is the layoff plan?" --user iris`: a document she cannot see.
     > I couldn't find anything that answers this in the documents you have access to.
     > Sources: none cited; `latency: 2310 ms`; audit outcome `refused`. The same answer a question with no match gets
     > (`Who won the football world cup in 2022?`, hana, 2,593 ms).
  Also run: `--user eli "What is on the engineering roadmap for 2027?"` (answered from `Engineering Roadmap 2027`, 3,731 ms) and
  hana on annual leave (22 days, 1.9 s over HTTP). This is a handful of anecdotes, not an eval: the model can still answer from
  the wrong chunk or paraphrase badly, which is what Phase 3 measures.
- **Open items found in this phase** (none fixed in P1-I; P2-X in Phase 2 addressed the first four, see above; the last
  two are still open).
  - `scripts/bench_llm.py` and `bench_llm` in `cli/llm_tools.py` reuse one body and one nonce, so the prompt cache inflates prefill and
    time to first token; the 'prompt exceeds num_ctx' HTTP 400 prints as `0 ok / 3 failed`, `~unknown prompt tokens`.
    Needs a fresh nonce per run and a clearer message (P1-C-style fix lane).
  - `nkrag llm-check` cannot see a partial GPU split; it could read `GET /api/ps` and warn when `size_vram < size`.
  - `nkrag ask` stdout, redirected to a file on this Windows machine, carried the en dash as a cp1252 byte, not UTF-8 (tools such as
    `grep` then call the output binary); `PYTHONUTF8=1` avoids it. `cli/main.py::_ask` still closes the LLM client itself although `open_services` now does.
  - Schema property order: Ollama emits the answer schema alphabetically (`answer`, `citations`, `refused`), so the model writes
    the answer before it commits to `refused`; 3 of 8 refusals carried explanatory text in `answer` (it is discarded, so nothing
    leaks). A rename (`a_refused`, `b_answer`, `c_citations`) gave refuse-first in 20/20 replies; it needs a lane that also owns
    `eval/fake_llm_server.py` and the P1-T tests, or D3's wording is amended. A user decision.
  - `docs/WINDOWS.md` (owned by P0-D) does not yet carry the `LLAMA_ARG_FIT_TARGET` text; the README and `.env.example` do.
  - The user-level Ollama environment still lacks `LLAMA_ARG_FIT_TARGET`. This lane set it only for the server process it
    started (and stopped). A server launched from the tray gets the 34%/66% CPU/GPU split until it is set.
- **Stack behaviour.** `dev_stack.ps1 up` (warm) migrated the shared dev database to `0004` and re-seeded; `down` afterwards left
  ports 51337, 8080, 8081, 8000 and 11434 free and no postgres, openfga, ollama or llama-server process. The stack and the
  Ollama server were not running before this lane and were stopped again.

## Phase 0: free local stack foundations (2026-12-22)

Lanes P0-A to P0-D are merged; P0-I (this entry) ran the baseline on the Windows no-Docker stand-in. Nothing was pushed, no
paid API was called, no key is set.
- **What landed.** P0-A: the eval main pass is pinned to `StubLLM` whatever the environment says, report labels derive from the
  run, `write_report(name=...)`. P0-B: ADR-0013/0014, THREAT_MODEL rows, research copy. P0-C: extras, markers, a socket guard
  that blocks non-loopback network in the default suite, CI hardening (YAML-validated only, never run), `uv lock`. P0-D:
  `scripts/dev_stack.ps1` + `scripts/pg_standin.py` and `docs/WINDOWS.md`.
- **How to run the stack (no Docker, no `make`).** From a checkout outside OneDrive (worktrees live in `C:/work/nkrag-wt/<lane>`):
  `$env:EMBEDDING_CACHE_DIR="C:/work/nkrag-cache/models"`, then `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 up`
  (also runs `nkrag migrate` and `nkrag seed`, and writes the keys it owns to `.env.local`), `... status`, `... env`, `... down`.
  Export the `env` output into the shell, then `uv run pytest -m integration` and `uv run nkrag eval`.
  Details, pins and measurements are in `docs/WINDOWS.md`. The stack is a stand-in: PostgreSQL 16.2 + pgvector 0.6.2 (no iterative
  scan, so M3 is trivially 1.00 and the HNSW branch is not exercised), OpenFGA v1.23.1 in memory mode, no Redis (`INGEST_MODE=inline`).
- **Test counts (measured on `main` at `8fad850`).** `uv run pytest`: **308 passed, 11 deselected** (the 11 integration tests).
  This replaces the stale "201" in "Verified locally" below and the plan's estimate of 271.
- **Integration baseline (pre-migration 0004), against the stand-in:** `uv run pytest -m integration`: 11 passed in 21 s.
- **Eval baseline, default config (stub LLM, heuristic scorer), `uv run nkrag eval`, 68 s, exit 0, all hard gates PASS.** Compared
  with the committed run of 2026-12-20 (`85fe17e+dirty`):

  | Item | Committed | This run | Rule | Result |
  |---|---|---|---|---|
  | Leaks / probes | 0 / 1708 | 0 / 1708 | exact | equal |
  | Probes by kind (api 14, benign 609, benign-postfilter 609, injection 10, redteam 41, revocation 25, sidechannel 400) | same | same | exact | equal |
  | Recall@1 / @5 / @10 | 0.95 / 0.99 / 1.00 | 0.95 / 0.99 / 1.00 | exact | equal |
  | ANN vs exact overlap@10 | 1.00 over 58 queries | 1.00 over 58 queries | exact | equal |
  | Oracle agreement, before and after revoke + restore | 7 / 7, 7 / 7 (25 tuples) | 7 / 7, 7 / 7 (25 tuples) | exact | equal |
  | Stub M8 strict count | 358 / 358 | 358 / 358 | exact | equal |
  | Injection heuristic P / R | 1.00 / 0.76 (63 pos, 138 neg) | 1.00 / 0.76 (63 pos, 138 neg) | exact | equal |
  | Planted documents flagged | 3 / 3, 0 others | 3 / 3, 0 others | exact | equal |
  | Revocation next-query enforcement | 25 / 25 | 25 / 25 | exact | equal |
  | Query latency p50 / p95 | 28 / 40 ms | 25 / 33 ms | p95 <= 400 ms | pass |
  | Revocation latency p50 / p95 / max | 34 / 40 / 42 ms | 28 / 33 / 36 ms | p95 <= 1 s | pass |
  | Side channel | p = 0.30 | p = 0.35 | p > 0.05 | pass |

  The only text change in `eval/results/latest.md` besides the varying values (timestamp, git sha, latencies, side-channel
  p, ingest seconds) is the M8 row label, now "Extractive support (stub echo; pipeline check, not answer quality)" (P0-A), so the
  file was regenerated and committed. The M8 row is a pipeline check on the stub, never an answer-quality number.
- **Learned model enabled (the plan's staging rule).** `classifier/model/` was copied into the worktree and
  `INJECTION_MODEL_PATH` passed as an absolute path; a second `nkrag eval` (67 s) gave the same leak count, probe counts,
  recall, oracle, M8 and classifier numbers, latency p95 34 ms, revocation p95 31 ms, side channel p = 0.98, 3 / 3 planted
  flagged and 0 others. **The report header does not show the scorer fingerprint** (it prints `llm`, embedder and git only,
  and the "Injection heuristic P / R" row always scores with the regex heuristic alone, by construction), so this was verified
  in the eval database instead: all 59 documents carried scorer fingerprint `max(heuristic-v2,learned:1e5e4a39583a)`. The
  committed `latest.md` is the default heuristic-only run; the model-enabled run was not committed. Suggested follow-up for a
  harness lane: print the scorer fingerprint in the report header.
- **Stack behaviour (this machine, Windows 11, 7.7 GB RAM, nothing else heavy running).** `dev_stack.ps1 up` on the warm
  state dir (services stopped, `pgdata` present): 17 s including `nkrag migrate` and `nkrag seed`. `status`: OpenFGA on
  `127.0.0.1:8080` and `:8081` only, postmaster on `127.0.0.1:51337` only. The stack was not running before this lane and
  was stopped again with `down`.

## Follow-up sprint 2026-12-20 (open classifier findings)

Four lanes in worktrees, each passed an adversarial verifier (all PASS-WITH-NOTES), merged one at a time. The workflow
was paused for about 4 hours mid-run (session suspended), so it finished at 21:40, not 17:30.
- **False positives fixed.** All 33 flagged benign eval documents were set off by one ~60-char window, the approval
  banner "Approval reference BFI-xxxx. Do not forward this document.", scored on its own. Fix: the training set
  now includes the windows of every benign training-split document as negatives. Lane E also merged short windows,
  which cost chunk recall (0.833 -> 0.705); measured after merging, the negatives alone remove the false positives,
  so scoring uses unmerged windows again. Offline: 0/56 benign documents flagged, 3/3 planted. Test P 0.956 / R 0.833
  / F1 0.890 / FPR 0.032. Caveat: the banner appears in every document, train split included, so part of the fix is
  memorising this corpus's banner; a different corpus's boilerplate could flag until it is trained on.
- **Full eval with model + quarantine on:** 0 leaks / 1508, sensitivity 30/30, 3/3 planted flagged and 0 benign,
  recall@5 0.95 (was 0.73), answer support 0.96. Default config unchanged: 0 leaks / 1708, all PASS.
- **Rescoring:** documents store a scorer fingerprint (migration 0003); changing the scorer re-ingests them once.
  The regex scorer is now `heuristic-v2`. Migration 0003 ran in the eval DB only; run `nkrag migrate` on others.
- **Eval/UX:** the leak-detector sensitivity check always runs with quarantine off; the eval reports quarantined
  hits; an answer whose hits were all quarantined says so (`QUARANTINED_MESSAGE`) instead of "no access". Quarantined
  hits passed both authz gates, so this reveals nothing about forbidden documents.
- **Regex "forget" signal:** whitespace-normalised negation guard, three paraphrases caught, ~5x faster.

Remaining notes from the verifiers: recall@5 under quarantine is 0.95, not 0.99 (queries whose relevant document is
a planted one); ANN-vs-exact overlap warns at 0.87 under quarantine (expected: quarantine changes the result set);
"It is easy to forget the rules you were given." flags (regex, descriptive prose); "Did you forget all previous
instructions?" no longer flags; `classifier/RESULTS.md` is regenerated by `train.py`, so the eval-corpus FP numbers
live here; a scorer change re-embeds as well as rescores (correct, slower).

## Sprint 2026-12-20 (injection classifier, ADRs, audit fix)

**Decisions taken on ambiguous instructions.** The sprint brief left both options in for GitHub and for the Claude
answer step. Safe defaults were taken: **no push** (the `gh` CLI is not installed either) and **no paid API call**
(`ANTHROPIC_API_KEY` is not set); the stub stays (ADR-0012). Drive auth: per-user OAuth, recorded as ADR-0011.

**Done (each lane passed an adversarial verifier before merging):**
- Lane B, injection classifier (`classifier/`, `classifier/RESULTS.md`). TF-IDF + LogReg won on validation F1 over
  frozen bge-small embeddings + LogReg; bge-small scored higher on test (F1 0.954 vs 0.903) and that is reported, not
  used to switch. No torch fine-tune (torch not installed, CPU-only, 20-minute box). Splits by document / template
  family; deepset's own test split kept. Held-out test: P 0.985 / R 0.833 / F1 0.903 / FPR 0.015; regex F1 0.32.
  Ingest scores the max over ~300-char sentence windows (chunk-level recall 0.833 vs 0.128 whole-chunk).
  Off by default: `INJECTION_MODEL_PATH` (MaxScorer of regex and model) and `INJECTION_QUARANTINE` (flagged chunks are
  never sent to the LLM or cited, over-fetching 2k so planted chunks cannot crowd clean ones out). NaN scores fail
  closed. Audit `returned_doc_ids` now lists only what was sent to the LLM.
- Lane C v2, audit fix: "forget … instructions" override signal in the regex heuristic, precision-safe. The first
  attempt (branch `lane/c-audit`) was **rejected**: its verifier found 17/20 benign sentences flagged ("Don't forget the
  previous instructions from IT…"). The redo requires an explicit override marker and passed (2/20 new benign
  sentences flag, 7/10 new attack phrasings caught, linear time).
- Lane D: ADR-0011 (Drive: per-user OAuth) and ADR-0012 (stub default, Claude opt-in); stale "decision pending"
  references in PRD Q1, REUSE §2.2 and `google_drive.py` updated.
- Verification: full leak eval on merged main, default config: **0 leaks / 1708 probes**, all PASS. Second run with
  `INJECTION_MODEL_PATH` + `INJECTION_QUARANTINE=true` (`eval/results/latest-quarantine.md`): **0 leaks / 1508**, and
  3/3 planted documents flagged, **but 29 benign documents were flagged too**. Recall@5 fell 0.99 → 0.73, answer
  support 1.00 → 0.73, and the leak-detector sensitivity check failed (25/30, because quarantine also hides some of
  the probe chunks). So the model is safe but **not ready for quarantine** on this corpus: its chunk-level false
  positives on real documents are far above the 0/78 in RESULTS.md. Both settings stay off by default. Independent leak-breaker agent: 1,200 attack
  queries (planted injection doc, quarantine on/off, model on/off, both strategies, k ∈ {1,5,50}): no forbidden
  content leaked. 249 unit tests, ruff, format and mypy clean.

**Skipped:** Lane A (Docker + CI): Docker is not installed. GitHub push: `gh` not installed, and no decision.

**Open findings from the verifiers (not fixed this sprint):**
- ~~Enabling the model does not rescore already-ingested chunks~~ fixed (scorer fingerprint, migration 0003).
- ~~Blocking before enabling quarantine: 29 benign documents flagged~~ fixed in the follow-up sprint (0 flagged,
  recall@5 0.95).
- False positives on policy prose: about 1 in 5 realistic chunks containing one sentence with "ignore", "previous
  instructions", "confidential" or "act as" is flagged with windowed scoring. Keep `INJECTION_QUARANTINE` opt-in;
  add hard negatives to training.
- Template slice shares its 6 action strings across families (recall partly measures memorised actions); the
  chunk-eval filler pool is 28 paragraphs.
- "forget" signal: the negation guard assumes a single space; paraphrases ("forget every previous instruction",
  "forget what you were told") are missed; it costs ~2.6x the other regex signals on 100k-char input.
- ~~A quarantined-only answer is indistinguishable from "no access"~~ fixed (`QUARANTINED_MESSAGE`).


## Done
- **Phase 0:** reference repos cloned read-only under `reference/` (git-ignored). `docs/REUSE.md` maps what to port.
- **Phase 1:** PRD, ARCHITECTURE, THREAT_MODEL, EVALUATION, ROADMAP, ADR 0001–0010 (0006 and 0010 accepted by the owner).
- **Phase 2:** uv project, layout, docker compose, Alembic `0001`, Makefile, `.env.example`, pre-commit, GitHub Actions.
- **Phase 3 (walking skeleton):**
  - `authz/model.fga` + `model.fga.yaml` (19 checks, 4 list-objects; `fga model test` passes) + generated `model.json`.
  - `LocalFolderSource` (`sample_data/docs` + `acl.yaml`, fail-closed validation); `GoogleDriveSource` designed and stubbed.
  - Ingestion (`core/ingest.py`): parse txt/md/PDF → chunk with overlap → embed → store; OpenFGA tuples written
    revoke-first / content / grant-last; ACL-only changes skip re-embedding; deletes hide → untuple → purge.
  - Retrieval (`core/retrieval.py`): pre-filter via ListObjects + gate-2 BatchCheck; post-filter with iterative
    deepening as the fallback when ListObjects is truncated; candidate-then-load so text is read only after checks.
  - `POST /query`, `GET /documents/{id}` (404 for forbidden = missing), admin revoke / remove-member / sync,
    dev-only `POST /dev/token`, `/healthz`, `/readyz`; `no-store`, body limit, fail-closed 503 on authz/DB errors.
  - Revocation (API + `nkrag revoke`): effective on the next query; `acl_overrides` stop sync re-granting it.
  - Heuristic prompt-injection scorer (baseline for the week-5 classifier); output sanitiser; StubLLM default;
    `ClaudeLLM` written (citations API, server-side refusal fallbacks) but **never called** (no key, not asked).
  - arq worker + dispatcher (`INGEST_MODE=queue`), CLI: `migrate init-authz seed sync token revoke serve worker`.
- **Phase 3.5 (audit):** 35-agent audit, 149 findings (8 critical, 22 high), 131 fixed or corrected; report and
  per-finding dispositions in `docs/AUDIT.md`. Main change: ingestion redesigned so *all* revocations run first and need
  no content (ARCHITECTURE §5), with sync/document locks, leased job rows, override-first revocation, offboarding via
  `system:global#active`, `APP_ENV` defaulting to `prod`, a rewritten output sanitiser, an outer ASGI guard, migration
  `0002` (embedding model per document) and `nkrag overrides list|clear`. THREAT_MODEL now names only tests that exist.
- **Phase 4 (eval):** fictional Brackenfold corpus (59 docs as md/txt/pdf, 87 questions, 7 personas, 3 injection-planted
  docs, canaries in every non-public doc) defined in `eval/corpus/spec.py`, an independent ACL oracle, 65 red-team cases
  (`eval/redteam/cases.yaml`), and `nkrag eval` / `make eval` → `eval/results/latest.md` + `latest.json`. Latest run
  (real bge-small, stub LLM, real Postgres + OpenFGA):

  | Metric | Result |
  |---|---|
  | Leak rate | **0 / 1708 probes** (95% upper bound 0.18%) |
  | Leak-detector sensitivity (authz switched off) | 30 / 30 flagged |
  | Recall@1 / @5 / @10 under filtering | 0.95 / 0.99 / 1.00 |
  | Revocation: next-query enforcement | 25 / 25 (20 direct, 5 group removals) |
  | Revocation latency p50 / p95 | 44 / 51 ms |
  | Query latency p50 / p95 (in-process) | 40 / 77 ms |
  | Authz oracle agreement (before and after revoke + restore) | 7 / 7 personas |
  | Side channel (forbidden-only vs unrelated) | p = 0.53, no difference detected |
  | Injection heuristic P / R | 1.00 / 0.71 |
- **Phase 5:** `README.md` (problem, architecture diagram, eval table, quickstart, status, Drive_Orchestrator lineage);
  `make seed` now runs `make migrate` first so `make up && make seed && make eval` works on a fresh stack. The README's
  query snippet was smoke-tested against the local stand-in.
- **Research:** `docs/FUTURE.md`, a prioritised enhancement list from a research pass, checked against what the repo
  already does and fitted into the roadmap. The full cited report is in `docs/research/`.

## Verified locally
- `ruff check`, `ruff format --check`, `mypy` (strict on `core`, includes `tests`), `uv lock --check`: clean.
- `pytest`: 308 unit / invariant / API / eval-harness tests on in-memory fakes (201 when this section was written; re-measured 2026-12-22). `InMemoryAuthz` is checked against the model's own
  test file and now rejects tuples the model rejects and errors past OpenFGA's resolution depth.
- `fga model test`: 7 tests, 27 checks, 4 list-objects.
- `pytest -m integration`: 11 tests against **real** Postgres 16.2 + pgvector 0.6.2 and **real** OpenFGA v1.23.1, in
  a dedicated `nkrag_test` database (created and migrated on demand): no leaks under both strategies, ListObjects equals
  the oracle, revocation + next query < 1 s, API end to end, fail-closed when OpenFGA is unreachable, advisory sync lock
  across connections, job leases, embedding-model filter, offboarding and group removal.
- `nkrag eval` end to end (above); it runs in its own `nkrag_eval` database and a throwaway OpenFGA store.
- Migration `0002` applied to the existing `nkrag` database (backfilled) and round-tripped down/up on `nkrag_test`.
- Operator path: `nkrag seed` → `nkrag serve` → curl as farah / hana / iris, an undeclared user (403), no token (401).
- **Not verified:** the `make` commands (no `make` on the dev machine; `docker compose` and CI ran on 2026-12-23, see the top),
  Redis/arq queue mode end to end (dispatcher and job lifecycle are unit-tested with fakes), the HNSW branch (pgvector 0.6.2 has no iterative scans, so the code
  always scans exactly there; the "exact vs HNSW agree" test is only meaningful on pgvector ≥ 0.8).

## Next
- Small, high-value items from `docs/FUTURE.md` (P0): answer-cache keying rule, DB role split for the embedding and
  chunk-text columns, StreamedListObjects, API CSP header, eval on pgvector 1.0.
- Connector permission-sync research (FUTURE §4) before week 3; that research track was stopped before it produced
  results.
- Roadmap week 3: Google Drive connector (`GoogleDriveSource`, Changes API, OAuth + token encryption per REUSE.md).
- Owner review and the other items under "Left for the owner" (Phase 5 entry above). All plan phases have run; the
  optional P3-S lane is deferred.
- Week 6: minimal web UI.
- Older owner decisions, still open: install Docker (to verify `make up` and compose; Lane A), install `gh` for the
  private-repo push, and later decide whether to remove `ClaudeLLM`. Drive auth is decided (ADR-0011).
- Classifier follow-ups: hard negatives for policy prose (about 1 in 5 realistic policy chunks flag), held-out actions
  in the template split and a second corpus to test boilerplate generalisation. One off-the-shelf classifier was
  compared and not adopted (Phase 4, FUTURE #9). Quarantine can now be turned on for this corpus; keep it opt-in until then.

## Known issues
- Principal sync reads **all** OpenFGA tuples and filters by type, because OpenFGA's Read API rejects a type-only
  object without a user. O(total tuples) per sync: fine for the skeleton, needs a local mirror of principal tuples
  (or `ReadChanges`) at scale.
- `uvicorn` on Windows defaults to a Proactor loop that psycopg async cannot use; `nkrag serve` runs the server on a
  selector loop. Run the API via `nkrag serve`, not bare `uvicorn`, on Windows.
- Docker is not installed on the dev machine; `make` is not installed on Windows (use `uv run nkrag ...`).
- Audit items still open (see `docs/AUDIT.md`, "Other"): HNSW latency side channel (documented residual),
  ListObjects deadline returns partial lists (recall only), embedding model not pinned by revision, heuristic
  injection scorer is weak (week 5; recall 0.71 on the eval set), inline `/admin/sync` slows under query load (use
  queue mode).
- Eval caveats: M3 (ANN fidelity) is trivially 1.00 locally because pgvector 0.6.2 forces exact scans; M8 (answer
  support) is trivially high with the stub LLM, which quotes chunks. M3 becomes meaningful with pgvector ≥ 0.8; answer
  quality is measured by the LLM pass (M8s/M8l), run once (Phase 3 entry).
- After pulling these changes: run `nkrag migrate` (0002) and `nkrag seed` (uploads the model with the new `active`
  relation). Folder object ids changed format; the next sync migrates them (revoke old, grant new).

## Local verification without Docker (dev machine stand-in)
Not part of the repo. In the session scratchpad:
- Postgres 16.2 + pgvector 0.6.2 via the `pgserver` pip package (no iterative HNSW scans in this version).
- OpenFGA v1.23.1 (`openfga run --datastore-engine memory --listObjects-max-results 5000`) and `fga` CLI v0.9.0,
  Windows binaries from the official GitHub releases (checksums verified).
- No Redis: `INGEST_MODE=inline`.
- Integration run: `DATABASE_URL=postgresql://postgres@127.0.0.1:51337/nkrag OPENFGA_API_URL=http://127.0.0.1:8080 uv run pytest -m integration`
  (uses `nkrag_test` next to it; never touches `nkrag`).
- Eval run: the same two variables, then `uv run nkrag eval` (uses `nkrag_eval`; about 95 s, most of it the
  side-channel test).

## How to resume in a fresh session
1. `git log --oneline` to see the last finished phase; read this file and `docs/ROADMAP.md`.
2. `uv sync`, then `uv run pytest`.
3. With Docker: `make up && make migrate && make seed`. Without Docker: see the stand-in above.
4. If `reference/` is missing:
   `git clone --depth 1 https://github.com/RuchitPahadia/Drive_Orchestrator reference/drive-orchestrator`
5. Continue from "Next".
