# Architecture Decision Records

Short records of decisions that are expensive to reverse. Template: [0000-template.md](0000-template.md).
Status is one of: Proposed, Accepted, Superseded by NNNN; an Accepted ADR may add "amended by NNNN", or say that it was
accepted by delegation with the owner's review still outstanding.

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-python-fastapi-uv.md) | Python 3.11+, FastAPI, uv, ruff, mypy, pytest | Accepted |
| [0002](0002-postgres-pgvector-hnsw.md) | PostgreSQL + pgvector (HNSW) as the vector store | Accepted |
| [0003](0003-redis-arq-job-queue.md) | Redis + arq for ingestion jobs; job state in Postgres | Accepted |
| [0004](0004-openfga-rebac.md) | OpenFGA (ReBAC) for document authorization | Accepted |
| [0005](0005-prefilter-retrieval.md) | Pre-filter retrieval by allowed documents, with a post-check gate | Accepted |
| [0006](0006-local-embeddings.md) | bge-small-en-v1.5 behind `Embedder`; fastembed (ONNX) runtime | Accepted |
| [0007](0007-llm-interface-stub-default.md) | `LLM` interface; stub by default, Claude when configured | Accepted, amended by [0013](0013-local-first-free-llm-stack.md) |
| [0008](0008-document-source-interface.md) | `DocumentSource` interface; LocalFolderSource now, Google Drive later | Accepted |
| [0009](0009-docker-compose-and-ci.md) | Docker compose for infra; GitHub Actions CI with service containers | Accepted |
| [0010](0010-identity-from-signed-token.md) | Caller identity from a verified bearer token, never the request body | Accepted |
| [0011](0011-drive-connector-per-user-oauth.md) | Google Drive connector authenticates per-user via OAuth | Accepted |
| [0012](0012-llm-answer-step-stub-default-claude-opt-in.md) | LLM answer step stays stub by default; Claude opt-in, unverified this sprint | Superseded by [0013](0013-local-first-free-llm-stack.md) |
| [0013](0013-local-first-free-llm-stack.md) | Local-first, free LLM stack: `openai_compat` provider, no paid key anywhere; supersedes 0012, amends 0007 | Accepted |
| [0014](0014-remote-llm-egress-and-gemini-eval-judge.md) | Remote LLM egress policy (loopback-only by default) and the guarded, eval-only Gemini judge | Accepted |
| [0015](0015-rebaselined-eval-targets.md) | Re-baselined eval targets for the local model: old targets retired, floors proposed only, no default changed | Accepted by delegation on 2026-12-22, owner review outstanding |
| [0016](0016-one-database-and-store-per-company.md) | Demo companies are isolated by one Postgres database and one OpenFGA store each | Accepted by delegation on 2026-12-23, owner review outstanding |
