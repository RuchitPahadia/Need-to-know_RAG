# 0005. Pre-filter retrieval by allowed documents, with a post-check gate

- Status: Accepted
- Date: 2026-12-20

## Context
Vector search must return only chunks from documents the user can view. The two standard strategies are
pre-filtering (restrict the search to allowed documents) and post-filtering (search everything, drop forbidden
hits, search deeper if too few remain). Full analysis: ARCHITECTURE §6.

## Decision
- **Default: pre-filter.** `ListObjects(user, viewer, document)` → `WHERE document_id = ANY(:allowed)` with pgvector
  iterative HNSW scans.
- **Always: gate 2.** `BatchCheck` every document in the result set before it leaves the process; drops are logged as P1 bugs.
- **Fallback:** post-filter with iterative deepening (N = 4k, ×4 per round, N_max = 2,000) when ListObjects truncates.
  Also used as a comparison arm in the eval.

## Rationale
1. Recall for low-privilege users: post-filtering degrades exactly for the users with the least access.
2. No unauthorized text is ever loaded into the API process.
3. No latency side channel revealing that restricted documents match a question.
4. Cost is bounded by the user's own viewable set, which is small for most users.

## Alternatives considered
- *Post-filter only:* simpler, scales to users who see everything, but fails points 1–3.
- *ACL-in-index (store principals on chunks):* fastest filter, but couples the index to permissions and turns
  revocation into a re-index (ADR-0004).

## Consequences
- An extra ListObjects round-trip per query (measured; a few ms at our scale).
- Users with very large viewable sets need the fallback, and later a permission-aware index (ARCHITECTURE §6.4).
