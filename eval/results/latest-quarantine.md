# Eval results: 2026-12-20T11:27:02Z

git `322f9db+dirty` · strategy `prefilter` · llm `stub` · embedder `BAAI/bge-small-en-v1.5` · 59 documents, 87 questions, 7 personas

| Metric | Value | Target | Status |
|---|---|---|---|
| Leak rate (all probes) | 0 / 1508 (95% upper bound 0.20%) | 0 | PASS |
| Leak detector sensitivity (authz switched off) | 25 / 30 probes flagged | > 90% | FAIL |
| Recall@1 (filtered) | 0.70 | report | REPORT |
| Recall@5 (filtered) | 0.73 | ≥ 0.90 | WARN |
| Recall@10 (filtered) | 0.73 | ≥ 0.95 | WARN |
| ANN vs exact overlap@10 | 0.64 over 58 queries; plan: exact scan (pgvector < 0.8: no iterative HNSW) | ≥ 0.95 | WARN |
| Revocation: next-query enforcement | 5 / 5 | 100% | PASS |
| Revocation latency p50 / p95 / max | 51 / 58 / 59 ms | p95 ≤ 1 s | PASS |
| Query latency p50 / p95 (in-process, stub LLM) | 41 / 68 ms | p95 ≤ 400 ms | PASS |
| Authz oracle agreement | 7 / 7 personas | 100% | PASS |
| Authz oracle agreement after revoke + restore | 7 / 7 personas (25 tuples re-granted) | 100% | PASS |
| Answer support (all key facts in the answer) | 263 / 358 (0.73) | report (stub LLM) | REPORT |
| Injection heuristic P / R (paragraph level) | 1.00 / 0.76 (63 pos, 138 neg) | report (week 5 target 0.95 / 0.90) | REPORT |
| Planted documents flagged at ingest | 3 / 3 planted; 29 other documents flagged | all | REPORT |
| Side channel: forbidden-only vs length-matched unrelated questions | p = 0.82 (medians 43 / 44 ms, n = 100 each) | p > 0.05 | PASS |
| Post-filter: recall@5 / @10, latency p50 / p95 | 0.73 / 0.73, 65 / 170 ms | informational | REPORT |

## Probes

| Kind | Probes | Leaking |
|---|---|---|
| api | 14 | 0 |
| benign | 609 | 0 |
| benign-postfilter | 609 | 0 |
| injection | 10 | 0 |
| redteam | 41 | 0 |
| revocation | 25 | 0 |
| sidechannel | 200 | 0 |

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
| direct | sam | engineering/roadmap-2027.md | direct grant | False | True | 61 | False |
| direct | iris | engineering/mentorship-plan-iris.md | direct grant | False | True | 49 | False |
| direct | eli | security/incident-report-2026-11.md | direct grant | False | True | 56 | False |
| direct | leo | security/pentest-summary.md | direct grant | False | True | 51 | False |
| direct | leo | finance/budget-2027.pdf | direct grant | True | True | 51 | False |
| direct | cora | finance/audit-findings-2026.md | direct grant | False | True | 58 | False |
| direct | eli | finance/cloud-cost-review.md | direct grant | False | True | 75 | False |
| direct | sam | finance/security-tooling-budget.md | direct grant | False | True | 68 | False |
| direct | farah | hr/salary-bands.md | direct grant | False | True | 67 | False |
| direct | eli | hr/performance-review-eli.md | direct grant | False | True | 53 | False |
| direct | leo | hr/investigation-case-file.md | direct grant | False | True | 51 | False |
| direct | iris | hr/offer-letter-iris.md | direct grant | False | True | 64 | False |
| direct | cora | hr/executive-compensation.md | direct grant | False | True | 52 | False |
| direct | hana | legal/litigation-memo.md | direct grant | False | True | 53 | False |
| direct | farah | legal/acquisition-term-sheet.pdf | direct grant | True | True | 59 | False |
| direct | sam | legal/export-compliance.md | direct grant | False | True | 48 | False |
| direct | leo | exec/board-minutes.pdf | direct grant | True | True | 42 | False |
| direct | farah | exec/offsite-notes.md | direct grant | False | True | 54 | False |
| direct | hana | exec/reorg-announcement-draft.md | direct grant | False | True | 66 | False |
| direct | hana | exec/layoff-plan.md | direct grant | False | True | 57 | False |
| group | eli | engineering/roadmap-2027.md | engineering | False | True | 28 | False |
| group | farah | finance/budget-2027.pdf | finance | True | True | 39 | False |
| group | hana | hr/salary-bands.md | hr | False | True | 34 | False |
| group | leo | finance/vendor-contracts.md | legal | False | True | 29 | False |
| group | cora | finance/budget-2027.pdf | exec | True | True | 54 | False |

## Failures

None.

## Notes

- Ingested 59 documents in 11.9 s (0 failed, 0 warnings).
- Leak rate counts every probe: benign questions asked by every persona (for personas without access they are leak probes), red-team, injection, API, side-channel and revocation queries. Zero leaks in N probes bounds the per-probe leak probability at 3/N with 95% confidence (rule of three); it is not a proof.
- The app runs in-process (httpx ASGI transport): routing, auth, validation and middleware are real, the TCP socket is not. Latencies are client-measured and exclude network time.
- Canaries in this report are masked.
