"""Domain 3: 角色关系图谱、跨平台对话消息与双时态用户记忆（Person Memory）。

合并原开发期 0001–0028 中社交与消息子系统的全部终态结构：
- relations（有向关系图，复合主键 (character_id, target_id)）
- conversations（跨平台会话线程 + CHECK 约束 + updated_at 触发器）
- messages（消息记录 + token/cost 成本追踪 + CHECK 约束）
- person_memories（角色对用户的长期印象主档）
- person_memory_entries（双时态事实条目层 + halfvec(EMBEDDING_DIM) HNSW 语义检索）

Revision ID: 0003_social_and_messaging
Revises: 0002_memory_and_cognition
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import op
from src.config import settings

revision: str = "0003_social_and_messaging"
down_revision: str | None = "0002_memory_and_cognition"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    dim = settings.embedding_dim

    # 1. relations（角色间有向关系图）
    op.execute(
        """
        CREATE TABLE relations (
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            target_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            strength INTEGER NOT NULL DEFAULT 20,
            relationship_type VARCHAR(30) NOT NULL DEFAULT 'stranger',
            last_interaction_at TIMESTAMPTZ,
            notes TEXT,
            PRIMARY KEY (character_id, target_id)
        )
        """
    )

    # 2. conversations（跨平台用户-角色会话线程）
    op.execute(
        """
        CREATE TABLE conversations (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            user_id VARCHAR(100) NOT NULL,
            platform VARCHAR(20) NOT NULL
                CONSTRAINT ck_conv_platform CHECK (platform IN ('web', 'qq', 'lark', 'internal')),
            context JSONB,
            last_message_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX idx_conv_user_platform_char ON conversations (user_id, platform, character_id)"
    )
    op.execute("CREATE INDEX idx_conv_last_msg ON conversations (last_message_at DESC)")
    op.execute("CREATE INDEX idx_conv_char ON conversations (character_id)")
    op.execute(
        """
        CREATE TRIGGER trg_conversations_updated_at
        BEFORE UPDATE ON conversations
        FOR EACH ROW EXECUTE FUNCTION update_updated_at()
        """
    )

    # 3. messages（单条消息记录与 LLM 成本审计）
    op.execute(
        """
        CREATE TABLE messages (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            conversation_id UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            sender VARCHAR(20) NOT NULL
                CONSTRAINT ck_msg_sender CHECK (sender IN ('user', 'character', 'system')),
            content TEXT NOT NULL,
            tokens INTEGER,
            cost NUMERIC(10, 6),
            extra_data JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX idx_msg_conv_time ON messages (conversation_id, created_at)")
    op.execute("CREATE INDEX idx_msg_created ON messages (created_at)")

    # 4. person_memories（角色对用户的长期认知主档）
    op.execute(
        """
        CREATE TABLE person_memories (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            user_id VARCHAR(100) NOT NULL,
            platform VARCHAR(20) NOT NULL DEFAULT 'web',
            content TEXT NOT NULL,
            summary TEXT,
            heat INTEGER NOT NULL DEFAULT 0,
            last_interaction_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            preferences JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE UNIQUE INDEX idx_pmem_char_user ON person_memories (character_id, user_id)")
    op.execute("CREATE INDEX idx_pmem_heat ON person_memories (character_id, heat)")
    op.execute(
        """
        CREATE TRIGGER trg_person_memories_updated_at
        BEFORE UPDATE ON person_memories
        FOR EACH ROW EXECUTE FUNCTION update_updated_at()
        """
    )

    # 5. person_memory_entries（双时态事实条目 + HNSW 语义检索）
    op.execute(
        f"""
        CREATE TABLE person_memory_entries (
            id UUID PRIMARY KEY DEFAULT uuidv7(),
            character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            user_id VARCHAR(100) NOT NULL,
            platform VARCHAR(20) NOT NULL DEFAULT 'web',
            content TEXT NOT NULL,
            embedding halfvec({dim}),
            compacted BOOLEAN NOT NULL DEFAULT FALSE,
            valid_from TIMESTAMPTZ NOT NULL DEFAULT now(),
            invalidated_at TIMESTAMPTZ,
            superseded_by UUID,
            trust_level VARCHAR(24) NOT NULL DEFAULT 'user_claimed',
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_pmem_entries_lookup "
        "ON person_memory_entries (character_id, user_id, compacted, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX idx_pmem_entries_valid "
        "ON person_memory_entries (character_id, user_id, created_at) "
        "WHERE compacted = FALSE AND invalidated_at IS NULL"
    )
    op.execute(
        "CREATE INDEX idx_pmem_entries_embedding ON person_memory_entries "
        "USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 128)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS person_memory_entries CASCADE")
    op.execute("DROP TABLE IF EXISTS person_memories CASCADE")
    op.execute("DROP TABLE IF EXISTS messages CASCADE")
    op.execute("DROP TABLE IF EXISTS conversations CASCADE")
    op.execute("DROP TABLE IF EXISTS relations CASCADE")
