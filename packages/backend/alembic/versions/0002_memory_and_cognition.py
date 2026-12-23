"""Domain 2: 情景记忆、反思、日记、规划与双时态语义事实账本。

合并原开发期 0001–0028 中记忆与认知子系统的全部终态结构：
- memory_episodes（16 HASH 分区 + halfvec(EMBEDDING_DIM) HNSW + 全文 GIN + 保留/重试索引）
- reflections（批次主题反思与跨期元反思 + HNSW 向量索引）
- reflection_sources（复合外键引用 memory_episodes）
- character_diaries（日/周/月/年叙事归档）
- plans（含 plan_date 幂等唯一索引、extend_count、reason、source_user_id 对话承诺来源索引）
- character_facts（SQL-native 双时态世界与邻里语义事实账本）

Revision ID: 0002_memory_and_cognition
Revises: 0001_core_world_characters
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import op
from src.config import settings

revision: str = "0002_memory_and_cognition"
down_revision: str | None = "0001_core_world_characters"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    dim = settings.embedding_dim

    # 1. memory_episodes（16 HASH 分区情景记忆表，直接以 settings.embedding_dim 建 halfvec 列）
    op.execute(
        f"""
        CREATE TABLE memory_episodes (
            id UUID NOT NULL DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            content TEXT NOT NULL,
            embedding halfvec({dim}),
            importance INTEGER NOT NULL DEFAULT 5,
            timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
            event_time TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            action_id VARCHAR(100),
            location VARCHAR(50),
            related_characters UUID[] NOT NULL DEFAULT ARRAY[]::UUID[],
            is_reflected BOOLEAN NOT NULL DEFAULT FALSE,
            is_duplicate BOOLEAN NOT NULL DEFAULT FALSE,
            materialized BOOLEAN NOT NULL DEFAULT FALSE,
            fail_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            next_retry_at TIMESTAMPTZ,
            source_type VARCHAR(20) NOT NULL DEFAULT 'action'
                CONSTRAINT memory_episodes_source_type_check
                CHECK (source_type IN ('action', 'conversation', 'reflection', 'event', 'gossip', 'archive')),
            trust_level VARCHAR(24) NOT NULL DEFAULT 'agent_observed',
            access_count INTEGER NOT NULL DEFAULT 0,
            last_accessed_at TIMESTAMPTZ,
            PRIMARY KEY (id, character_id)
        ) PARTITION BY HASH (character_id)
        """
    )

    for i in range(16):
        part = f"memory_episodes_p{i:02d}"
        op.execute(
            f"CREATE TABLE {part} PARTITION OF memory_episodes FOR VALUES WITH (MODULUS 16, REMAINDER {i})"
        )
        op.execute(
            f"ALTER TABLE {part} SET ("
            "autovacuum_vacuum_scale_factor = 0.05, "
            "autovacuum_analyze_scale_factor = 0.02)"
        )

    op.execute("CREATE INDEX idx_mem_char_time ON memory_episodes (character_id, timestamp DESC)")
    op.execute("CREATE INDEX idx_mem_char_imp ON memory_episodes (character_id, importance)")
    op.execute("CREATE INDEX idx_mem_related ON memory_episodes USING gin (related_characters)")
    op.execute(
        "CREATE INDEX idx_mem_unreflected ON memory_episodes (character_id) WHERE is_reflected = FALSE"
    )
    op.execute(
        "CREATE INDEX idx_mem_unmaterialized ON memory_episodes (timestamp) "
        "WHERE materialized = FALSE AND fail_count < 5"
    )
    op.execute(
        "CREATE INDEX idx_mem_retention ON memory_episodes (importance, timestamp) WHERE importance <= 6"
    )
    op.execute(
        "CREATE INDEX idx_mem_embedding_hnsw ON memory_episodes "
        "USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 128)"
    )
    op.execute(
        "CREATE INDEX idx_mem_content_fts ON memory_episodes "
        "USING gin (to_tsvector('simple', content))"
    )

    # 2. reflections（两层认知反思 + HNSW 向量索引）
    op.execute(
        f"""
        CREATE TABLE reflections (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            content TEXT NOT NULL,
            tier INTEGER NOT NULL DEFAULT 1,
            importance INTEGER NOT NULL DEFAULT 5,
            source_reflection_ids JSONB,
            embedding halfvec({dim}),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX idx_refl_char_time ON reflections (character_id, created_at DESC)")
    op.execute(
        "CREATE INDEX idx_reflections_embedding ON reflections "
        "USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 128)"
    )

    # 3. reflection_sources（反思→情景记忆多对多关联，复合外键级联删除）
    op.execute(
        """
        CREATE TABLE reflection_sources (
            reflection_id UUID NOT NULL REFERENCES reflections(id) ON DELETE CASCADE,
            memory_id UUID NOT NULL,
            memory_character_id UUID NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (reflection_id, memory_id, memory_character_id),
            CONSTRAINT fk_reflection_sources_memory
                FOREIGN KEY (memory_id, memory_character_id)
                REFERENCES memory_episodes(id, character_id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_refl_sources_memory ON reflection_sources (memory_id, memory_character_id)"
    )

    # 4. character_diaries（叙事日记归档）
    op.execute(
        """
        CREATE TABLE character_diaries (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            period VARCHAR(20) NOT NULL,
            diary_date TIMESTAMPTZ NOT NULL,
            diary_end_date TIMESTAMPTZ,
            title VARCHAR(200),
            content TEXT NOT NULL,
            mood VARCHAR(50),
            generated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX idx_diary_char_date ON character_diaries (character_id, diary_date)")
    op.execute("CREATE INDEX idx_diary_char_period ON character_diaries (character_id, period, diary_date)")

    # 5. plans（长期/短期/当日计划 + 对话承诺来源索引）
    op.execute(
        """
        CREATE TABLE plans (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            type VARCHAR(20) NOT NULL,
            title VARCHAR(200) NOT NULL,
            description TEXT,
            reason TEXT,
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            priority INTEGER NOT NULL DEFAULT 3,
            deadline TIMESTAMPTZ,
            plan_date DATE,
            progress INTEGER NOT NULL DEFAULT 0,
            extend_count INTEGER NOT NULL DEFAULT 0,
            source_user_id VARCHAR(100),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_plans_updated_at
        BEFORE UPDATE ON plans
        FOR EACH ROW EXECUTE FUNCTION update_updated_at()
        """
    )
    op.execute("CREATE INDEX idx_plans_char_status ON plans (character_id, status)")
    op.execute(
        "CREATE UNIQUE INDEX uq_plans_daily_char_date "
        "ON plans (character_id, plan_date, title) WHERE type = 'daily' AND plan_date IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX idx_plans_source_user "
        "ON plans (character_id, source_user_id) WHERE source_user_id IS NOT NULL"
    )

    # 6. character_facts（SQL-native 双时态世界与邻里语义事实账本）
    op.execute(
        """
        CREATE TABLE character_facts (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            subject VARCHAR(80) NOT NULL,
            predicate VARCHAR(60) NOT NULL,
            content TEXT NOT NULL,
            trust_level VARCHAR(24) NOT NULL DEFAULT 'agent_observed',
            source_character_id UUID REFERENCES characters(id) ON DELETE SET NULL,
            valid_from TIMESTAMPTZ NOT NULL DEFAULT now(),
            invalidated_at TIMESTAMPTZ,
            superseded_by UUID,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_char_facts_active "
        "ON character_facts (character_id, subject, valid_from DESC) WHERE invalidated_at IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS character_facts CASCADE")
    op.execute("DROP TABLE IF EXISTS plans CASCADE")
    op.execute("DROP TABLE IF EXISTS character_diaries CASCADE")
    op.execute("DROP TABLE IF EXISTS reflection_sources CASCADE")
    op.execute("DROP TABLE IF EXISTS reflections CASCADE")
    op.execute("DROP TABLE IF EXISTS memory_episodes CASCADE")
