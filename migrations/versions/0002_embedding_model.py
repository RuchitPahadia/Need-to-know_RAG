"""Track the embedding model per document, so vectors from different models are never compared.
Also: acl_events.still_has_access becomes nullable (NULL = unknown or not applicable, e.g. sync events).

Revision ID: 0002
Revises: 0001
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE documents ADD COLUMN embedding_model text NOT NULL DEFAULT ''")
    op.execute(
        """
        UPDATE documents d SET embedding_model = coalesce(
            (SELECT c.embedding_model FROM chunks c WHERE c.document_id = d.id LIMIT 1), '')
        """
    )
    op.execute("ALTER TABLE acl_events ALTER COLUMN still_has_access DROP NOT NULL")
    op.execute("CREATE INDEX acl_events_at ON acl_events (at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS acl_events_at")
    op.execute("UPDATE acl_events SET still_has_access = false WHERE still_has_access IS NULL")
    op.execute("ALTER TABLE acl_events ALTER COLUMN still_has_access SET NOT NULL")
    op.execute("ALTER TABLE documents DROP COLUMN embedding_model")
