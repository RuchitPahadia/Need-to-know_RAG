"""Initial schema: documents, chunks (pgvector HNSW), ingestion jobs, audit, ACL events/overrides.

Mirrors docs/ARCHITECTURE.md §3. The vector dimension (384) must equal core.config.EMBEDDING_DIM.

Revision ID: 0001
Revises:
Create Date: 2026-12-20
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.execute(
        """
        CREATE TABLE documents (
            id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            source             text        NOT NULL,
            source_doc_id      text        NOT NULL,
            title              text        NOT NULL,
            mime_type          text        NOT NULL,
            content_sha256     text        NOT NULL,
            acl_sha256         text        NOT NULL,
            chunk_count        int         NOT NULL DEFAULT 0,
            status             text        NOT NULL DEFAULT 'active'
                               CHECK (status IN ('active', 'deleted')),
            source_modified_at timestamptz,
            indexed_at         timestamptz,
            created_at         timestamptz NOT NULL DEFAULT now(),
            updated_at         timestamptz NOT NULL DEFAULT now(),
            UNIQUE (source, source_doc_id)
        )
        """
    )

    op.execute(
        """
        CREATE TABLE chunks (
            id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            document_id     uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            ordinal         int  NOT NULL,
            text            text NOT NULL,
            char_start      int  NOT NULL,
            char_end        int  NOT NULL,
            page            int,
            token_count     int  NOT NULL,
            embedding       vector(384) NOT NULL,
            embedding_model text NOT NULL,
            injection_score real,
            created_at      timestamptz NOT NULL DEFAULT now(),
            UNIQUE (document_id, ordinal)
        )
        """
    )
    # Same HNSW parameters as Drive_Orchestrator (docs/REUSE.md §2.4).
    op.execute(
        "CREATE INDEX chunks_embedding_hnsw ON chunks "
        "USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 128)"
    )
    op.execute("CREATE INDEX chunks_document_id ON chunks (document_id)")

    op.execute(
        """
        CREATE TABLE ingestion_jobs (
            id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            kind            text NOT NULL CHECK (kind IN ('upsert', 'delete', 'sync')),
            source          text NOT NULL,
            source_doc_id   text,
            idempotency_key text NOT NULL UNIQUE,
            status          text NOT NULL DEFAULT 'queued'
                            CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'dead')),
            attempts        int  NOT NULL DEFAULT 0,
            last_error      text,
            created_at      timestamptz NOT NULL DEFAULT now(),
            started_at      timestamptz,
            finished_at     timestamptz
        )
        """
    )
    op.execute("CREATE INDEX ingestion_jobs_status ON ingestion_jobs (status, created_at)")

    op.execute(
        """
        CREATE TABLE query_audit (
            id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id           text NOT NULL,
            asked_at          timestamptz NOT NULL DEFAULT now(),
            k                 int  NOT NULL,
            returned_doc_ids  uuid[] NOT NULL,
            postcheck_dropped int  NOT NULL DEFAULT 0,
            strategy          text NOT NULL,
            latency_ms        int  NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX query_audit_user_time ON query_audit (user_id, asked_at DESC)")

    op.execute(
        """
        CREATE TABLE acl_events (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            actor            text NOT NULL,
            action           text NOT NULL,
            subject          text NOT NULL,
            object           text NOT NULL,
            still_has_access boolean NOT NULL,
            at               timestamptz NOT NULL DEFAULT now()
        )
        """
    )

    op.execute(
        """
        CREATE TABLE acl_overrides (
            subject    text NOT NULL,
            relation   text NOT NULL,
            object     text NOT NULL,
            created_by text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (subject, relation, object)
        )
        """
    )


def downgrade() -> None:
    for table in ("acl_overrides", "acl_events", "query_audit", "ingestion_jobs", "chunks", "documents"):
        op.execute(f"DROP TABLE IF EXISTS {table}")
