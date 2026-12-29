"""Person Memory 追加层事实条目模型。

每次用户交互抽取的新事实以 append-only 方式追加写入本表；后台压缩任务在未压缩条目达到阈值后
合并进 `person_memories.content` 主档并置 `compacted=TRUE` 软归档。支持向量语义召回、
双时态冲突失效（`valid_from` / `invalidated_at` / `superseded_by`）与原句溯源。
"""

from datetime import datetime
from uuid import UUID

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import Boolean, ForeignKey, Index, String, Text, Uuid, text
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column
from uuid6 import uuid7

from src.config import settings
from src.db.base import Base


class PersonMemoryEntry(Base):
    """角色对用户的单条事实条目（append-only）"""

    __tablename__ = "person_memory_entries"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7, comment="条目 ID，UUID v7")
    character_id: Mapped[UUID] = mapped_column(
        ForeignKey("characters.id", ondelete="CASCADE"),
        comment="角色 ID",
    )
    user_id: Mapped[str] = mapped_column(String(100), comment="用户标识，如 qq_123456")
    platform: Mapped[str] = mapped_column(String(20), default="web", comment="来源平台：web/qq/lark/internal")
    content: Mapped[str] = mapped_column(Text, comment="事实内容，一条一句独立事实")
    # 语义召回向量（与 settings.embedding_dim 对齐）；NULL 时检索回退二元组重叠
    embedding: Mapped[list[float] | None] = mapped_column(
        HALFVEC(settings.embedding_dim),
        nullable=True,
        comment="语义向量（NULL 时回退二元组重叠）",
    )
    compacted: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否已合并进主档")
    # 双时态与来源可信分级：新事实可自动失效旧冲突事实，避免长期记忆自相矛盾
    valid_from: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default="now()",
        comment="事实生效时间",
    )
    invalidated_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        comment="事实被新事实推翻/失效的时间（NULL 表示仍有效）",
    )
    superseded_by: Mapped[UUID | None] = mapped_column(
        Uuid,
        nullable=True,
        comment="替代本条目的新条目 ID",
    )
    trust_level: Mapped[str] = mapped_column(
        String(24),
        default="user_claimed",
        comment="来源可信度分级（system_verified/agent_observed/user_claimed/gossip_hearsay）",
    )
    source_message_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"),
        nullable=True,
        comment="溯源原句对应的用户消息 ID（消息超期清理后自动置空，保留 source_quote）",
    )
    source_quote: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="不可变对话原句摘录（最多 160 字，用于记忆抽屉与纪念册可验证溯源）",
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default="now()",
        comment="创建时间",
    )

    __table_args__ = (
        # 未压缩查询（组合主档装配）：(角色, 用户, 压缩态) + 时间倒序
        Index("idx_pmem_entries_lookup", "character_id", "user_id", "compacted", "created_at"),
        # 有效未压缩条目部分索引（双时态检索热路径）
        Index(
            "idx_pmem_entries_valid",
            "character_id",
            "user_id",
            "created_at",
            postgresql_where=text("compacted = FALSE AND invalidated_at IS NULL"),
        ),
        Index(
            "idx_pmem_entries_source_msg",
            "source_message_id",
            postgresql_where=text("source_message_id IS NOT NULL"),
        ),
    )
