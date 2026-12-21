"""Architecture v5: bi-temporal character_facts ledger, episode event_time, and plan commitment source.

Revision ID: 0028_character_facts_and_commitment_source
Revises: 0027_cognitive_memory_v3
Create Date: 2026-12-20
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0028_character_facts_and_commitment_source"
down_revision: str | None = "0027_cognitive_memory_v3"
branch_labels: str | Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    # 1. 角色级双时态语义事实账本（SQL-native 实体关系三元组 + 生效/失效时间窗）
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS character_facts (
            id UUID PRIMARY KEY,
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            subject VARCHAR(80) NOT NULL,
            predicate VARCHAR(60) NOT NULL,
            content TEXT NOT NULL,
            trust_level VARCHAR(24) NOT NULL DEFAULT 'agent_observed',
            valid_from TIMESTAMPTZ NOT NULL DEFAULT now(),
            invalidated_at TIMESTAMPTZ,
            superseded_by UUID,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_char_facts_active
        ON character_facts (character_id, subject, valid_from DESC)
        WHERE invalidated_at IS NULL
        """
    )

    # 2. MemoryEpisode 显式区分事件发生时刻 event_time 与入库时刻 created_at（防止冷启动 seed_lore 混淆）
    op.execute("ALTER TABLE memory_episodes ADD COLUMN IF NOT EXISTS event_time TIMESTAMPTZ")
    op.execute("UPDATE memory_episodes SET event_time = timestamp WHERE event_time IS NULL")

    # 3. Plan 记录对话承诺来源用户，支撑计划完成后的定向异步回信
    op.execute("ALTER TABLE plans ADD COLUMN IF NOT EXISTS source_user_id VARCHAR(100)")
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_plans_source_user
        ON plans (character_id, source_user_id)
        WHERE source_user_id IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_plans_source_user")
    op.execute("ALTER TABLE plans DROP COLUMN IF EXISTS source_user_id")
    op.execute("ALTER TABLE memory_episodes DROP COLUMN IF EXISTS event_time")
    op.execute("DROP INDEX IF EXISTS idx_char_facts_active")
    op.execute("DROP TABLE IF EXISTS character_facts")
