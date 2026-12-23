"""角色级双时态语义事实账本模型（SQL-native Entity/Relation Fact Ledger）。

区别于 append-only 的情景记忆（memory_episodes），本表记录角色对小镇世界与邻里的
当前有效语义事实（如“春树在摄影部担任主摄”“咖啡店周三歇业”）：
当新事实与同 (character_id, subject, predicate) 旧事实冲突时，旧行标记 invalidated_at
与 superseded_by，天然避免向量检索反复召回过时的环境认知。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column
from uuid6 import uuid7

from src.db.base import Base


class CharacterFact(Base):
    """角色双时态语义事实行。"""

    __tablename__ = "character_facts"
    __table_args__ = (
        Index(
            "idx_char_facts_active",
            "character_id",
            "subject",
            "valid_from",
            postgresql_where="invalidated_at IS NULL",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7, comment="事实 ID")
    character_id: Mapped[UUID] = mapped_column(
        ForeignKey("characters.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属角色",
    )
    subject: Mapped[str] = mapped_column(String(80), nullable=False, comment="事实主语（邻里名/场景/事物）")
    predicate: Mapped[str] = mapped_column(String(60), nullable=False, comment="事实谓词（职业/状态/喜好/去向）")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="自然语言事实陈述")
    trust_level: Mapped[str] = mapped_column(
        String(24),
        default="agent_observed",
        comment="来源可信分级（system_verified/agent_observed/gossip_hearsay）",
    )
    source_character_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("characters.id", ondelete="SET NULL"),
        nullable=True,
        comment="信息来源角色 ID（多智能体归属追踪；NULL 表示自观察或系统权威）",
    )
    valid_from: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default="now()",
        comment="事实生效时间",
    )
    invalidated_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        comment="被新事实取代失效的时间（NULL 表示当前有效）",
    )
    superseded_by: Mapped[UUID | None] = mapped_column(
        nullable=True,
        comment="取代本条的新事实 ID",
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default="now()",
        comment="入库时间",
    )
