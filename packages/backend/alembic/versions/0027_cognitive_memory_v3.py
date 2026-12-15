"""Cognitive memory v3: bi-temporal person memory, trust provenance, access stats, and emotion vectors.

Revision ID: 0027_cognitive_memory_v3
Revises: 0026_next_gen_architecture
Create Date: 2026-12-15
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0027_cognitive_memory_v3"
down_revision: str | None = "0026_next_gen_architecture"
branch_labels: str | Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    # 1. PersonMemoryEntry 双时态冲突失效与来源可信分级
    op.execute(
        "ALTER TABLE person_memory_entries ADD COLUMN IF NOT EXISTS valid_from TIMESTAMPTZ NOT NULL DEFAULT now()"
    )
    op.execute("ALTER TABLE person_memory_entries ADD COLUMN IF NOT EXISTS invalidated_at TIMESTAMPTZ")
    op.execute("ALTER TABLE person_memory_entries ADD COLUMN IF NOT EXISTS superseded_by UUID")
    op.execute(
        "ALTER TABLE person_memory_entries "
        "ADD COLUMN IF NOT EXISTS trust_level VARCHAR(24) NOT NULL DEFAULT 'user_claimed'"
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_pmem_entries_valid
        ON person_memory_entries (character_id, user_id, created_at)
        WHERE compacted = FALSE AND invalidated_at IS NULL
        """
    )

    # 2. MemoryEpisode 来源可信分级与召回引用计数（父表变更自动传播到全部 HASH 子分区）
    op.execute(
        "ALTER TABLE memory_episodes ADD COLUMN IF NOT EXISTS trust_level VARCHAR(24) NOT NULL DEFAULT 'agent_observed'"
    )
    op.execute("ALTER TABLE memory_episodes ADD COLUMN IF NOT EXISTS access_count INTEGER NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE memory_episodes ADD COLUMN IF NOT EXISTS last_accessed_at TIMESTAMPTZ")

    # 3. CharacterState 连续二维情绪向量（Valence-Arousal）
    op.execute(
        "ALTER TABLE character_states ADD COLUMN IF NOT EXISTS mood_valence DOUBLE PRECISION NOT NULL DEFAULT 0.0"
    )
    op.execute(
        "ALTER TABLE character_states ADD COLUMN IF NOT EXISTS mood_arousal DOUBLE PRECISION NOT NULL DEFAULT 0.35"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE character_states DROP COLUMN IF EXISTS mood_arousal")
    op.execute("ALTER TABLE character_states DROP COLUMN IF EXISTS mood_valence")

    op.execute("ALTER TABLE memory_episodes DROP COLUMN IF EXISTS last_accessed_at")
    op.execute("ALTER TABLE memory_episodes DROP COLUMN IF EXISTS access_count")
    op.execute("ALTER TABLE memory_episodes DROP COLUMN IF EXISTS trust_level")

    op.execute("DROP INDEX IF EXISTS idx_pmem_entries_valid")
    op.execute("ALTER TABLE person_memory_entries DROP COLUMN IF EXISTS trust_level")
    op.execute("ALTER TABLE person_memory_entries DROP COLUMN IF EXISTS superseded_by")
    op.execute("ALTER TABLE person_memory_entries DROP COLUMN IF EXISTS invalidated_at")
    op.execute("ALTER TABLE person_memory_entries DROP COLUMN IF EXISTS valid_from")
