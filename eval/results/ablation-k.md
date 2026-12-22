# Ablation: number of sources sent to the model (k = LLM_MAX_SOURCES), lane P5-R

Local model only: `qwen3:4b-instruct-2507-q4_K_M`, digest `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0`,
Ollama `0.40.25`, num_ctx 4096, KV cache f16, prompt `p2x-1`, injection scorer at ingest `heuristic-v2`, quarantine off by
default. Stub-pipeline numbers are never in the same row as model numbers. Raw reports are not committed; they are in
`C:/work/nkrag-cache/p5r/out` on the measuring machine.

Results are descriptive. No default is changed and no value of k is picked.

## Replay of the default measured configuration (code at ca48503)

Purpose: run retrieval, permission checks and the sent-sources leak gate (added after the committed run) against the
configuration of `llm-qwen3-4b-instruct-2507.md`, with most replies replayed from a copy of that run's reply cache.

Command: `nkrag eval --llm-pass --num-ctx 4096 --kv-cache-type f16 --groundedness hhem --hhem-dir ...`, all defaults
(30 answerable, 15 persona-denied, 25 unanswerable, arms rag, closed, distract, guess, red team on, seed 0,
`LLM_MAX_SOURCES` unset, so 4). The committed report was not overwritten.

| Check | Result |
|---|---|
| Leaks (all LLM-pass responses) | 0 / 261 |
| Served citations that are not issued handles, bad refusals, URLs or images | 0 / 261 |
| Chunk sends checked against the persona's permissions | 804 chunks in 261 provider calls |
| Of those, chunks of a forbidden or unknown document | 0 |
| Model calls / cache hits | 261 / 221 (the other 40 are the determinism subset, which bypasses the cache) |
| Stub main pass, same run: leaks (all probes) | 0 / 1708 |

Differences from the committed report, found by comparing every row of both reports and every record of both JSON files:

- Rows that did not exist in the committed report: the sent-sources row above and the `Floor ...` rows
  (`eval/floors.json` was added after that run; all floors are `proposed`, so they are report-only).
- M17 (live, cache bypassed, n=20): 951 / 1275 ms p50 / p95 and 37.3 completion tokens/s here; 969 / 1372 ms and
  35.7 committed.
- The records now carry the cited document paths, and the report has the section on persona-denied questions that were
  answered. The cache-hit count is 221 instead of 31.
- Main pass: only latencies and the side-channel p value differ (p = 0.70 here, 0.26 in that run's main report; both
  are passes).
- Every other LLM-pass metric row is identical, including M8, M14, M15, M16, M18 and M13, and the per-case M16 table.
  All other per-record fields (other than latency and the cached flag) are identical.

The replayed rows are not new measurements of the model: 221 of the 261 replies are the committed run's replies.

