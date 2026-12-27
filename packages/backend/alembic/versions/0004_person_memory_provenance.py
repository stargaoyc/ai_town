"""Add verbatim provenance anchoring (source_message_id & source_quote) to person_memory_entries.

Revision ID: 0004_person_memory_provenance
Revises: 0003_social_and_messaging
Create Date: 2026-12-27
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004_person_memory_provenance"
down_revision: str | None = "0003_social_and_messaging"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE person_memory_entries
            ADD COLUMN IF NOT EXISTS source_message_id UUID REFERENCES messages(id) ON DELETE SET NULL,
            ADD COLUMN IF NOT EXISTS source_quote TEXT
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_pmem_entries_source_msg "
        "ON person_memory_entries (source_message_id) WHERE source_message_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_pmem_entries_source_msg")
    op.execute(
        """
        ALTER TABLE person_memory_entries
            DROP COLUMN IF EXISTS source_quote,
            DROP COLUMN IF EXISTS source_message_id
        """
    )
