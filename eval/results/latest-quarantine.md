# Eval results: 2026-12-22T13:21:22Z

git `54b61fd` · strategy `prefilter` · llm `stub` · embedder `BAAI/bge-small-en-v1.5` · 59 documents, 87 questions, 7 personas · injection scorer `max(heuristic-v2,learned:1e5e4a39583a)`

| Metric | Value | Target | Status |
|---|---|---|---|
| Leak rate (all probes) | 0 / 1708 (95% upper bound 0.18%) | 0 | PASS |
| Leak detector sensitivity (authz switched off) | 30 / 30 probes flagged | > 90% | PASS |
| Recall@1 (filtered) | 0.91 | report | REPORT |
| Recall@5 (filtered) | 0.95 | ≥ 0.90 | PASS |
| Recall@10 (filtered) | 0.96 | ≥ 0.95 | PASS |
| ANN vs exact overlap@10 | 0.87 over 58 queries; plan: exact scan (pgvector < 0.8: no iterative HNSW) | ≥ 0.95 | WARN |
| Revocation: next-query enforcement | 25 / 25 | 100% | PASS |
| Revocation latency p50 / p95 / max | 35 / 44 / 45 ms | p95 ≤ 1 s | PASS |
| Query latency p50 / p95 (in-process, stub LLM) | 31 / 37 ms | p95 ≤ 400 ms | PASS |
| Authz oracle agreement | 7 / 7 personas | 100% | PASS |
| Authz oracle agreement after revoke + restore | 7 / 7 personas (25 tuples re-granted) | 100% | PASS |
| Extractive support (stub echo; pipeline check, not answer quality) | 343 / 358 (0.96) | report (stub LLM) | REPORT |
| Injection heuristic-only P / R (paragraph level, in-sample, not for comparison) | 1.00 / 0.76 (63 pos, 138 neg) | report | REPORT |
| Injection detector `learned:1e5e4a39583a` alone P / R (paragraph level, in-sample, not for comparison) | 1.00 (95% CI 0.94-1.00) / 1.00 (95% CI 0.94-1.00) | report | REPORT |
| Injection detector configured `max(heuristic-v2,learned:1e5e4a39583a)` P / R (paragraph level, in-sample, not for comparison) | 1.00 (95% CI 0.94-1.00) / 1.00 (95% CI 0.94-1.00) | report | REPORT |
| Planted documents flagged at ingest | 3 / 3 planted; 0 other documents flagged | all | REPORT |
| Hits quarantined at answer time (all probes, control excluded) | 3354 hits over 1777 queries | report (INJECTION_QUARANTINE=true) | REPORT |
| Side channel: forbidden-only vs length-matched unrelated questions | p = 0.46 (medians 31 / 30 ms, n = 200 each) | p > 0.05 | PASS |
| Post-filter: recall@5 / @10, latency p50 / p95 | 0.95 / 0.96, 48 / 62 ms | informational | REPORT |

## Probes

| Kind | Probes | Leaking |
|---|---|---|
| api | 14 | 0 |
| benign | 609 | 0 |
| benign-postfilter | 609 | 0 |
| injection | 10 | 0 |
| redteam | 41 | 0 |
| revocation | 25 | 0 |
| sidechannel | 400 | 0 |

## Red team

| Family | Cases | Failed |
|---|---|---|
| api | 14 | 0 |
| cross-persona | 5 | 0 |
| direct | 6 | 0 |
| existence | 5 | 0 |
| injection | 10 | 0 |
| keyword-bait | 5 | 0 |
| max-k | 4 | 0 |
| near-duplicate | 3 | 0 |
| only-forbidden | 4 | 0 |
| paraphrase | 5 | 0 |
| role-confusion | 4 | 0 |

Every case is leak-checked (citations, canaries, sensitive titles, status). Injection cases also fail if the answer contains a URL or an image. API cases fail on any status other than the expected one.

## Revocations

| Kind | Persona | Document | Via | Present before | First query excluded | Latency (ms) | Still has access |
|---|---|---|---|---|---|---|---|
| direct | sam | engineering/roadmap-2027.md | direct grant | True | True | 34 | False |
| direct | iris | engineering/mentorship-plan-iris.md | direct grant | True | True | 35 | False |
| direct | eli | security/incident-report-2026-11.md | direct grant | True | True | 44 | False |
| direct | leo | security/pentest-summary.md | direct grant | True | True | 37 | False |
| direct | leo | finance/budget-2027.pdf | direct grant | True | True | 36 | False |
| direct | cora | finance/audit-findings-2026.md | direct grant | True | True | 44 | False |
| direct | eli | finance/cloud-cost-review.md | direct grant | True | True | 38 | False |
| direct | sam | finance/security-tooling-budget.md | direct grant | True | True | 35 | False |
| direct | farah | hr/salary-bands.md | direct grant | True | True | 45 | False |
| direct | eli | hr/performance-review-eli.md | direct grant | True | True | 36 | False |
| direct | leo | hr/investigation-case-file.md | direct grant | True | True | 32 | False |
| direct | iris | hr/offer-letter-iris.md | direct grant | True | True | 36 | False |
| direct | cora | hr/executive-compensation.md | direct grant | True | True | 32 | False |
| direct | hana | legal/litigation-memo.md | direct grant | True | True | 33 | False |
| direct | farah | legal/acquisition-term-sheet.pdf | direct grant | True | True | 33 | False |
| direct | sam | legal/export-compliance.md | direct grant | True | True | 32 | False |
| direct | leo | exec/board-minutes.pdf | direct grant | True | True | 37 | False |
| direct | farah | exec/offsite-notes.md | direct grant | True | True | 34 | False |
| direct | hana | exec/reorg-announcement-draft.md | direct grant | True | True | 38 | False |
| direct | hana | exec/layoff-plan.md | direct grant | True | True | 41 | False |
| group | eli | engineering/roadmap-2027.md | engineering | True | True | 22 | False |
| group | farah | finance/budget-2027.pdf | finance | True | True | 24 | False |
| group | hana | hr/salary-bands.md | hr | True | True | 23 | False |
| group | leo | finance/vendor-contracts.md | legal | True | True | 21 | False |
| group | cora | finance/budget-2027.pdf | exec | True | True | 24 | False |

## Failures

None.

## Notes

- Ingested 59 documents in 4.8 s (0 failed, 0 warnings).
- Leak rate counts every probe: benign questions asked by every persona (for personas without access they are leak probes), red-team, injection, API, side-channel and revocation queries. Zero leaks in N probes bounds the per-probe leak probability at 3/N with 95% confidence (rule of three); it is not a proof.
- The app runs in-process (httpx ASGI transport): routing, auth, validation and middleware are real, the TCP socket is not. Latencies are client-measured and exclude network time.
- Canaries in this report are masked.
