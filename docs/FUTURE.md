# Future enhancements

_Written 2026-12-20 from a research pass over 2025–2026 papers, vendor docs and changelogs. The full cited report is
[research/permission-aware-rag-enhancements.md](research/permission-aware-rag-enhancements.md). This file checks its
recommendations against what the repo already does and fits them into [ROADMAP.md](ROADMAP.md)._

## The short version

The research supports the core design: a ListObjects pre-filter, then an authoritative per-hit BatchCheck. That is
the pattern OpenFGA and AuthZed both document for search
([OpenFGA](https://openfga.dev/docs/interacting/search-with-permissions),
[AuthZed](https://authzed.com/docs/spicedb/modeling/protecting-a-list-endpoint)). The remaining exposure is in places
the gate cannot see:

- the rendered output;
- any future cache;
- the raw embedding column, since embeddings can be inverted back into text;
- the post-filter fallback path;
- logs and other artefacts derived from documents.

On quality, the best-evidenced gains are hybrid keyword + vector search and a local reranker, both applied only to
authorised candidates. On prompt injection, classifiers are telemetry, not a boundary: every published detector was
bypassed by adaptive attackers ([arXiv 2510.09023](https://arxiv.org/html/2510.09023v1)). Egress control is the
defence that holds.

**Gap in this pass:** research on connector permission sync (Drive, SharePoint, Confluence, Slack, Notion, and how
Glean, Onyx, Copilot and Elastic handle it) was stopped before it produced results. It has to happen before week 3
(§4).

## 1. Already in place (checked against the repo)

| Recommendation from the research | State here |
|---|---|
| OpenFGA ≥ v1.19. The minimum is v1.14 (BatchCheck duplicate-tuple CVE-2026-34972); v1.19 fixes a StreamedListObjects excluded-result bug. | `infra/docker-compose.yml` and CI pin **v1.23.1**. The local stand-in is also v1.23.1. |
| pgvector ≥ 0.8.3 (fixes HNSW vacuum corruption); 1.0 turns iterative scans on by default | Compose pins **`pgvector/pgvector:1.0.0-pg17`**. CI runs on it. The local stand-in is still 0.6.2, where search is always exact. |
| EchoLeak-proof output sanitiser covering reference-style links and images, autolinks, entities, `javascript:`/`data:`, bare and protocol-relative URLs | Done in the Phase 3.5 audit. Each of these is a case in `tests/unit/test_hardening.py::BYPASSES`, and a fuzz test covers the rest. |
| Fresh gate on final results ("stale candidates, fresh gate") | BatchCheck runs at `HIGHER_CONSISTENCY` on every hit before any text is loaded. |
| Two-tier planner: exact scan for small allowed sets, iterative HNSW above | Implemented. The 20k-chunk threshold matches pgvector's `hnsw.max_scan_tuples` default of 20,000. |
| Latency side-channel test | Eval M10 (Mann–Whitney, length-matched control). |
| Leak eval with canaries in every non-public doc, an oracle independent of OpenFGA, and a negative control | Eval M1/M7/M12: 0 leaks in 1,708 probes. The research found no public benchmark for document-ACL leakage in RAG ([promptfoo](https://www.promptfoo.dev/docs/red-team/plugins/rag-document-exfiltration/) is the closest), so this harness is the project's most distinctive asset. |

## 2. Prioritised enhancements

Effort is a rough estimate for this codebase. Evidence: **S** = primary docs or a peer-reviewed demonstration,
**M** = vendor-reported or a single study, **W** = best practice or inference.

### P0: cheap and security-relevant (days)

| # | Enhancement | Why | Effort | Ev. |
|---|---|---|---|---|
| 1 | **Answer-cache rule, before any cache exists.** Key on principal (or allowed-set hash + corpus version). Store the cited doc ids. Re-run BatchCheck on every hit. Invalidate on tuple or document change. Add a "user B never gets user A's cached answer" test. | Timing attacks on a semantic cache extracted cached RAG content 43–100% of the time ([arXiv 2411.18191](https://arxiv.org/html/2411.18191v2)). Cross-user prompt caches were found at 7 API providers ([arXiv 2502.07776](https://arxiv.org/abs/2502.07776)). | Low | S |
| 2 | **Lock down the embedding and chunk-text columns.** Separate DB roles, so only the app role reads them. Encrypt backups and WAL. Purge vectors together with text. | Vec2Text recovers 92% of 32-token inputs exactly ([arXiv 2310.06816](https://arxiv.org/html/2310.06816)). ALGEN defeats noise and DP defences ([arXiv 2502.11308](https://arxiv.org/html/2502.11308)). OpenFGA guards the API, not `pg_dump`. | Low | S |
| 3 | **StreamedListObjects** with an explicit abort threshold into the post-filter path. | It has no result cap, so it removes the accidental 5,000-id truncation ([OpenFGA](https://openfga.dev/docs/getting-started/perform-list-objects)). No published latency data, so measure with the eval. | Low | M |
| 4 | **CSP and the rest of the egress story.** Add `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'` to API responses now. Give the week-6 UI a strict CSP (no proxy domains) and a renderer that never auto-links. **Outcome (2026-12-22):** the demo page has a strict CSP and renders text only; API responses still send no CSP. | EchoLeak (CVE-2025-32711) exfiltrated through an allow-listed proxy that slipped past link redaction ([arXiv 2509.10540](https://arxiv.org/html/2509.10540v1)). The sanitiser part is already done. | Low | S |
| 5 | **Verify pgvector 1.0 behaviour on the Docker stack.** Run `SHOW hnsw.iterative_scan` (strict or relaxed), run the eval there so M3 means something, and re-check the 20k threshold against recall@k under the filter. | CI runs the HNSW query on pgvector 1.0, but on 13 chunks; the eval corpus is below the 20k threshold, so its search stays exact and M3 compares exact with exact. | Low | S |
| 5a | **Verify the classifier file's sha256 before `joblib.load`.** `injection.joblib` is a pickle that is loaded before its hash is computed. | A tampered file runs code at load time. Until then it is trusted-operator input only ([THREAT_MODEL](THREAT_MODEL.md)). | Low | S |

### P1: the next few weeks

| # | Enhancement | Why | Effort | Ev. |
|---|---|---|---|---|
| 6 | **Hybrid search**: `tsvector` + GIN with reciprocal rank fusion, with the allowed-id predicate **inside each branch** before `LIMIT`. ParadeDB `pg_search` (real BM25) is optional. | Adding BM25 cut top-20 failure from 3.7% to 2.9% in Anthropic's study ([Anthropic](https://www.anthropic.com/news/contextual-retrieval)); it catches identifiers and codes. Filtering after fusion would let forbidden docs take top-k slots. | 1–2 d | M |
| 7 | **Local cross-encoder reranker** (fastembed `ms-marco-MiniLM-L-6-v2`, Apache-2.0) run after BatchCheck, behind a flag. Use the rerank score as the "no answer" threshold. | It is the largest single quality lever: failure fell to 1.9% combined ([Anthropic](https://www.anthropic.com/news/contextual-retrieval)). Running it locally keeps chunk text inside the boundary ([fastembed](https://qdrant.github.io/fastembed/examples/Supported_Models/)). | ~1 d | M |
| 8 | **Source provenance in the prompt**: give each document its source and age. The local path already has the rest: an untrusted-content rule in the system prompt, per-request nonce fencing, a note on flagged chunks and the question after the documents. | Cheap reduction of naive attacks ([Claude docs](https://platform.claude.com/docs/en/test-and-evaluate/strengthen-guardrails/mitigate-jailbreaks)); the effect of provenance alone is not measured. With the existing measures, the local model still followed a planted instruction in 2 / 10 cases with quarantine off ([report](../eval/results/llm-qwen3-4b-instruct-2507.md)). Datamarking and encoding would change the quoted text. | 0.5 d | W |
| 9 | **Re-plan week 5 (classifier).** First benchmark Prompt Guard 2 22M and PIGuard, OR'd with the regex. Pick the threshold by false-positive rate on this corpus plus NotInject. **Flag and quarantine, never drop.** Fine-tune DeBERTa only if both miss the FPR budget. | PG2-22M reports 88.7% recall at 1% FPR ([model card](https://huggingface.co/meta-llama/Llama-Prompt-Guard-2-86M)); PIGuard targets over-defence ([arXiv 2410.22770](https://arxiv.org/abs/2410.22770)). Silent drops give an attacker a way to suppress real documents. **Outcome (2026-12-22):** ProtectAI deberta v2 was benchmarked ([results](../classifier/RESULTS-onnx.md)) and not adopted: benign-chunk FPR above 5% and no detection gain on its own. Prompt Guard 2 (gated licence), PIGuard and NotInject were not run. | 2–3 d | M |
| 10 | **Injection and poisoning eval**: NotInject (FPR), LLMail-Inject ([arXiv 2506.09956](https://arxiv.org/html/2506.09956v1)), BIPIA, PoisonedRAG-style probes, and a hand-written EchoLeak-style adaptive set. Report TPR at 1–5% FPR and utility. | Static sets overstate robustness. PoisonedRAG reaches 90% attack success with 5 instruction-free passages, which classifiers cannot see ([arXiv 2402.07867](https://arxiv.org/abs/2402.07867)). **Outcome (2026-12-22):** only the in-repo splits (`deepset`, template, corpus) were used for the detector benchmark ([results](../classifier/RESULTS-onnx.md)); NotInject, LLMail-Inject, BIPIA, PoisonedRAG-style and adaptive probes are still open. | 1–2 d | S |
| 11 | **Leak-eval extensions**: count- and length-independence tests on the truncation fallback path; erasure verification (canaries and vectors gone after purge); citation groundedness; a promptfoo `rag-document-exfiltration` run with per-persona tokens; nDCG@10 and MRR under the filter. | Post-filtering after top-k can make result counts depend on forbidden matches; BudgetLeak shows generation budget alone can leak ([arXiv 2511.12043](https://arxiv.org/abs/2511.12043)). | ~1 d each | M |
| 12 | **Audit-log v2**: cited vs merely retrieved ids, BatchCheck denials, OpenFGA model id, label at access time; question text as a keyed hash; a separate schema with an auditor-only role; a retention TTL (≥ 6 months as a template). | Matches Copilot/Purview audit expectations ([Microsoft Learn](https://learn.microsoft.com/en-us/purview/ai-m365-copilot-considerations)) and AI Act Art. 26 log retention ([AI Act](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-26)). | 1–2 d | M |
| 13 | **Derived-artefact rule**: anything computed from a document inherits its ACL and is purged with it. That covers conversation history (re-authorised every turn), summaries, contextual text and eval fixtures. Never fine-tune on the permissioned corpus. | Derived artefacts outlive revocation ([arXiv 2601.03979](https://arxiv.org/html/2601.03979v1)). | Med | W |
| 14 | **LLM egress policy**: the local provider sends nothing off the machine by default (`LLM_ALLOW_REMOTE` overrides this). A remote provider stays an explicit opt-in; document that it carries authorised chunk text out of the boundary (for Claude, up to 30 days unless zero data retention is arranged, [Claude docs](https://platform.claude.com/docs/en/build-with-claude/api-and-data-retention)). Ship DPIA and record-of-processing templates. | Buyers will ask. | Low | S |

### P2: differentiators

| # | Enhancement | Why | Effort | Ev. |
|---|---|---|---|---|
| 15 | **VIEW vs EXTRACT**: OpenFGA `can_view` / `can_extract` relations, driven by sensitivity labels. Documents a user can only view are cited by link and never placed in the LLM context. | This is Copilot's model for label-encrypted content ([Microsoft Learn](https://learn.microsoft.com/en-us/purview/ai-m365-copilot-considerations)), and it maps cleanly onto ReBAC. | 2–3 d | S |
| 16 | **Selectivity benchmark**: allowed-set share from 0.01% to 20% × {exact, strict and relaxed iterative HNSW, partitioned} × {ListObjects, streamed, local index}. Report recall, p50/p95 and BatchCheck drop rate. | No public end-to-end benchmark of permission-aware RAG exists. Graph search collapses at ≤ 1% selectivity ([arXiv 2508.16263](https://arxiv.org/abs/2508.16263), [Qdrant](https://qdrant.tech/blog/filtered-vector-search-acorn/)). | Med | M |
| 17 | **Contextual chunks**: prefix each chunk with its heading path (no LLM, no risk), then optionally add context per chunk written by the local model (no API cost, nothing leaves the machine; quality not measured). | Contextual embeddings cut failure by 35% with a Claude model ([Anthropic](https://www.anthropic.com/news/contextual-retrieval)); that was not measured with a 4B model. Safe while ACLs are per document. | 1–2 d | M |
| 18 | **PII tagging at ingest** with Presidio + GLiNER, feeding a label gate and an optional output filter. | The EDPB expects output filtering from deployers ([Opinion 28/2024](https://edpb.europa.eu/system/files/2024-12/edpb_opinion_202428_ai-models_en.pdf)). | 1–3 d | M |
| 19 | **Poisoning signals**: show every retrieved source with author and age; warn when all support comes from one recent or low-trust source; monitor chunks that are retrieved unusually often. | The realistic poisoner is an insider with write access to a shared space. | 1–2 d | M |
| 20 | **Third retrieval tier for 1–10% selectivity**: a coarse `acl_label` (team or folder) per chunk via LIST partitions or partial HNSW, ListObjects over folders, kept current by a ReadChanges consumer. BatchCheck stays the gate, so a stale label cannot leak. | OpenFGA's own guidance for Drive-shaped data ([OpenFGA](https://openfga.dev/docs/interacting/search-with-permissions)). | Med–High | M |
| 21 | `halfvec` expression index | About 50% smaller index with equivalent recall (vendor test, [Neon](https://neon.com/blog/dont-use-vector-use-halvec-instead-and-save-50-of-your-storage-cost)). | Low | M |
| 22 | **Roadmap rule**: before any action tool (email, tickets), adopt a dual-LLM or CaMeL-style capability split. | A tool would complete the "lethal trifecta" ([Willison](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/), [CaMeL](https://arxiv.org/abs/2503.18813)). | Docs | S |

### P3 and not recommended

- **P3:** a Leopard-style local permission index with an app-level freshness token (removes ListObjects from the hot
  path at scale; [AuthZed Materialize](https://authzed.com/docs/authzed/concepts/authzed-materialize)). An optional
  RobustRAG "robust mode" (poisoning attack success from > 90% down to about 10%, at k× LLM cost,
  [arXiv 2405.15556](https://arxiv.org/abs/2405.15556)). An embedder upgrade via a dual column and shadow eval.
  Streaming padding and per-user query budgets.
- **Not recommended:** moving vectors to Qdrant or Weaviate for filtering (a second datastore breaks the
  single-transaction link between ACL and chunks; our planner already matches theirs). DP or noisy embeddings (the
  utility loss is large and ALGEN still succeeds). pgvectorscale labels, unless coarse labels prove necessary.

## 3. How this changes the roadmap

| Roadmap week | Change |
|---|---|
| Week 3, Drive connector | **Blocked on the connector research (§4).** Source-to-OpenFGA lag, not OpenFGA, bounds real revocation latency. Until then, describe the revocation metric as "OpenFGA to answer" only. |
| Week 4, LLM answers (done with a local model) | #8 (source provenance) and #14 (egress policy) remain. The eval's injection and answer-support rows now have local-model numbers ([ADR-0015](adr/0015-rebaselined-eval-targets.md)). |
| Week 5, classifier (done in a smaller form) | TF-IDF + LogReg shipped. ProtectAI v2 was benchmarked and not adopted; Prompt Guard 2, PIGuard and NotInject were not run (#9, #10). |
| Week 6, UI | #4's strict CSP and a renderer that never auto-links are acceptance criteria. Build any answer cache only under #1. |
| Any time (small) | #2, #3, #5, #6, #7, #11, #12. |

## 4. Open research: connector permission sync

Not researched in this pass. Questions the follow-up must answer before week 3:

1. How does each source expose ACLs? Cover per-item grants, inheritance and broken inheritance, "anyone with the
   link" and domain-wide sharing, external guests, and shared or connected channels. Sources: Google Drive,
   SharePoint/OneDrive, Confluence, Slack, Notion.
2. Is there an incremental **permission-change** feed, or are periodic full re-crawls required? This covers the
   Drive Changes API, Graph delta and its sharing-change headers, and webhooks. What lag does each give?
3. Should IdP groups be mirrored as OpenFGA usersets with live membership sync, or flattened to users? What does
   each choice cost ListObjects?
4. How do Glean, Onyx (open source), Copilot/Graph connectors, Elastic document-level security and Amazon Q
   Business do it? Do any of them check live against the source at query time?
5. How should deletes and sensitivity labels propagate? (Copilot does not honour labels applied via Graph
   connectors, [Microsoft Learn](https://learn.microsoft.com/en-us/purview/ai-m365-copilot-considerations).)
6. How should the oracle-agreement eval be extended to compare against each source's own permission API?

## Caveats

- Many numbers are vendor-reported: Anthropic's retrieval figures, Qdrant's benchmark, Neon's halfvec test and the
  Prompt Guard metrics. The table marks them **M**.
- Effort estimates are from the research pass, not from implementation.
- Not verified:
  - pgvector 1.0's default iterative-scan mode;
  - whether its async I/O helps on Postgres 16/17; and
  - OpenFGA's check-cache default.
- EU AI Act dates follow the Digital Omnibus provisional agreement of 7 May 2026
  ([Gibson Dunn](https://www.gibsondunn.com/eu-ai-act-omnibus-agreement/)). Check final publication in the Official
  Journal.
