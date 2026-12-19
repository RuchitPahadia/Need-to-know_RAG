# Status

_Last updated: 2026-12-20, end of Phase 1 (requirements and design). Waiting for owner review before Phase 2._

## Done
- **Phase 0:** reference repos cloned read-only under `reference/` (git-ignored). `docs/REUSE.md` maps what to port.
- **Phase 1:** `docs/PRD.md`, `docs/ARCHITECTURE.md`, `docs/THREAT_MODEL.md`, `docs/EVALUATION.md`,
  `docs/ROADMAP.md`, `docs/adr/0001–0010`.

## Open decisions (owner)
1. **Docker is not installed on the dev machine.** Phase 2+ integration tests and `make eval` need Postgres+pgvector,
   Redis and OpenFGA. Options: install Docker Desktop (recommended), Docker Engine inside the existing WSL Ubuntu, or
   build with in-memory fakes locally and rely on CI for integration (requires pushing to GitHub).
2. ADR-0010 (Proposed): identity from a signed bearer token instead of a `user_id` body field.
3. ADR-0006 (Proposed): fastembed (ONNX) instead of sentence-transformers as the default embedding runtime.
4. (Week 4) default Claude model: `claude-opus-5-5` vs `claude-haiku-5-5`.

## Next
- Phase 2: repository scaffold (uv project, layout, docker compose, Makefile, CI, pre-commit, Alembic migrations).

## Known issues
- None yet (no code).

## How to resume in a fresh session
1. `git log --oneline` to see the last finished phase; read this file and `docs/ROADMAP.md`.
2. If `reference/` is missing:
   `git clone --depth 1 https://github.com/RuchitPahadia/Drive_Orchestrator reference/drive-orchestrator`
3. Continue from "Next". The original brief's phases: 2 scaffold → 3 walking skeleton → 4 eval harness → 5 README/handoff.
