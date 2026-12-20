"""Track which injection scorer produced each document's chunk scores, so a scorer change re-ingests it.

Existing rows get '' (unknown scorer): the next sync treats them as changed and rescores them once.

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE documents ADD COLUMN scorer_fingerprint text NOT NULL DEFAULT ''")


def downgrade() -> None:
    op.execute("ALTER TABLE documents DROP COLUMN scorer_fingerprint")
