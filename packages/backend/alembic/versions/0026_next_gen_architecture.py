"""Next-gen architecture schema: action_ends_at, location index, and outbox_events.

Revision ID: 0026_next_gen_architecture
Revises: 0025_plan_reason
Create Date: 2026-12-14
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0026_next_gen_architecture"
down_revision: str | None = "0025_plan_reason"
branch_labels: str | Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE character_states ADD COLUMN IF NOT EXISTS action_ends_at TIMESTAMPTZ")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_char_states_location ON character_states (location) WHERE location IS NOT NULL"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS outbox_events (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            event_type VARCHAR(80) NOT NULL,
            aggregate_type VARCHAR(50) NOT NULL,
            aggregate_id VARCHAR(100) NOT NULL,
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            published_at TIMESTAMPTZ
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_outbox_unpublished ON outbox_events (created_at) WHERE published_at IS NULL"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_outbox_aggregate ON outbox_events (aggregate_type, aggregate_id)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_outbox_aggregate")
    op.execute("DROP INDEX IF EXISTS idx_outbox_unpublished")
    op.execute("DROP TABLE IF EXISTS outbox_events")
    op.execute("DROP INDEX IF EXISTS idx_char_states_location")
    op.execute("ALTER TABLE character_states DROP COLUMN IF EXISTS action_ends_at")
