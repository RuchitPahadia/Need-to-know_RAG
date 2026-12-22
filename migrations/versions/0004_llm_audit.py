"""Audit v2: record which model call served a query (provider, model, outcome, latency, endpoint class).

Metadata only, never content. Existing rows keep NULL (unknown) / 0 / 'none'.

Revision ID: 0004
Revises: 0003
"""

from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE query_audit
            ADD COLUMN llm_provider       text,
            ADD COLUMN llm_model          text,
            ADD COLUMN llm_outcome        text,
            ADD COLUMN llm_latency_ms     int,
            ADD COLUMN quarantined        int  NOT NULL DEFAULT 0,
            ADD COLUMN llm_endpoint_class text NOT NULL DEFAULT 'none'
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE query_audit
            DROP COLUMN llm_endpoint_class,
            DROP COLUMN quarantined,
            DROP COLUMN llm_latency_ms,
            DROP COLUMN llm_outcome,
            DROP COLUMN llm_model,
            DROP COLUMN llm_provider
        """
    )
