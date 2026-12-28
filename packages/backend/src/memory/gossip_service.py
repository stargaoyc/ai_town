"""传闻传播服务 - 群体动力学的核心机制

好友的高重要性经历以「第二手记忆」扩散到角色：
- 内容取自源记忆原文（模板拼接，非 LLM 编造，保证事实不漂移）
- importance 减半：传闻保真度随传播递减
- 每好友每窗口最多传播 1 条：复用 source_type + related_characters 列去重，
  不引入新表（少加概念）；窗口语义 = 「同一好友的连续八卦合并为一条印象」
- 传闻经既有 search_hybrid 管线自然回流后续决策，无需额外注入路径
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.config import settings
from src.db.models import Character, MemoryEpisode, Relation
from src.memory.admission import TrustLevel
from src.memory.episode_service import EpisodeService

logger = get_logger()

# 传闻正文截断：第二手记忆只需保留事件主干
_GOSSIP_CONTENT_MAX_CHARS = 120


class GossipService:
    """从好友的高重要性记忆中生成角色的第二手记忆"""

    def __init__(self, session: AsyncSession, episode_service: EpisodeService):
        self.session = session
        self.episode_service = episode_service

    async def propagate_from_friends(self, character_id: UUID) -> int:
        """拉取好友近窗内的显著经历，为角色创建传闻记忆

        Returns:
            实际创建的传闻条数（0 = 本 Tick 无可传播内容）
        """
        cfg = settings
        if not cfg.gossip_enabled:
            return 0

        friends = await self._friend_ids(character_id, min_strength=cfg.gossip_relation_min)
        if not friends:
            return 0

        cutoff = datetime.now(UTC) - timedelta(hours=cfg.gossip_window_hours)
        sources = await self._notable_episodes(friends, cutoff)
        if not sources:
            return 0

        propagated = 0
        for source in sources:
            if propagated >= cfg.gossip_max_per_tick:
                break
            friend_id = source.character_id
            # 去重键 = (好友, 窗口)：已有该好友的传闻则本窗口不再重复
            if await self._already_heard(character_id, friend_id, cutoff):
                continue
            # 单源传播上限——直接复用已加载的 source 实体，避免按 id 跨 16 分区散射扫描
            if await self._source_listeners_exhausted(source, cutoff):
                continue

            created = await self._create_second_hand(
                character_id=character_id,
                source=source,
                importance=max(2, source.importance // 2),
            )
            if created is not None:
                propagated += 1

        if propagated:
            logger.info("gossip_propagated", character_id=str(character_id), count=propagated)
        return propagated

    async def _friend_ids(self, character_id: UUID, min_strength: int) -> list[UUID]:
        """关系强度达标的好友列表（传闻沿既有社交关系流动）"""
        stmt = select(Relation.target_id).where(
            Relation.character_id == character_id,
            Relation.strength >= min_strength,
        )
        result = await self.session.execute(stmt)
        return [row[0] for row in result.all()]

    async def _notable_episodes(self, friend_ids: list[UUID], cutoff: datetime) -> list[MemoryEpisode]:
        """好友近窗内达到重要性门槛的一手亲历事件（排除二手传闻、低可信听闻与重复记忆）。"""
        stmt = (
            select(MemoryEpisode)
            .join(Character, Character.id == MemoryEpisode.character_id)
            .where(
                MemoryEpisode.character_id.in_(friend_ids),
                MemoryEpisode.timestamp >= cutoff,
                MemoryEpisode.importance >= settings.gossip_importance_threshold,
                # 传闻不再二次传播且阻断低可信听闻洗白：仅允许一手亲身经历外传
                MemoryEpisode.source_type == "action",
                MemoryEpisode.trust_level != TrustLevel.GOSSIP_HEARSAY.value,
                MemoryEpisode.is_duplicate.is_(False),
                Character.is_active.is_(True),
            )
            .order_by(MemoryEpisode.importance.desc(), MemoryEpisode.timestamp.desc())
            .limit(10)
        )
        return list((await self.session.execute(stmt)).scalars())

    async def _already_heard(self, character_id: UUID, friend_id: UUID, cutoff: datetime) -> bool:
        stmt = (
            select(func.count())
            .select_from(MemoryEpisode)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.source_type == "gossip",
                MemoryEpisode.timestamp >= cutoff,
                # PostgreSQL UUID[] 包含判断：related_characters @> ARRAY[friend_id]
                MemoryEpisode.related_characters.contains([friend_id]),
            )
        )
        return bool(await self.session.scalar(stmt))

    async def _source_listeners_exhausted(self, source_or_id: MemoryEpisode | UUID, cutoff: datetime) -> bool:
        """统计单条源记忆在窗口内已产生的传闻数，达到上限返回 True

        优先直接读取已持有的 MemoryEpisode 实体，彻底消除无分区键的 16 分区散射查询；
        保留传 UUID 的向后兼容回退路径。
        """
        if isinstance(source_or_id, MemoryEpisode):
            source: MemoryEpisode | None = source_or_id
        else:
            source = (
                await self.session.execute(select(MemoryEpisode).where(MemoryEpisode.id == source_or_id))
            ).scalar_one_or_none()
        if source is None:
            return False
        stmt = (
            select(func.count())
            .select_from(MemoryEpisode)
            .where(
                MemoryEpisode.source_type == "gossip",
                MemoryEpisode.timestamp >= cutoff,
                MemoryEpisode.related_characters.contains([source.character_id]),
                MemoryEpisode.importance == max(2, source.importance // 2),
            )
        )
        count = int(await self.session.scalar(stmt) or 0)
        return count >= settings.gossip_max_listeners_per_source

    async def _create_second_hand(
        self, character_id: UUID, source: MemoryEpisode, importance: int
    ) -> MemoryEpisode | None:
        # 纵深防御：即使绕过 _notable_episodes 直接调用，也坚决阻断二手传闻经两跳洗白成事实
        if (
            getattr(source, "source_type", None) == "gossip"
            or getattr(source, "trust_level", None) == TrustLevel.GOSSIP_HEARSAY.value
        ):
            logger.debug(
                "gossip_second_hop_blocked",
                listener_id=str(character_id),
                source_character_id=str(source.character_id),
            )
            return None

        friend_name = await self.session.scalar(select(Character.name).where(Character.id == source.character_id))
        if not friend_name:
            return None
        snippet = source.content[:_GOSSIP_CONTENT_MAX_CHARS]
        content = f"听{friend_name}说：{snippet}"
        created = await self.episode_service.create_episode(
            character_id,
            content,
            importance=importance,
            location=None,
            related_characters=[source.character_id],
            source_type="gossip",
            trust_level=TrustLevel.GOSSIP_HEARSAY.value,
            skip_llm_scoring=True,
        )
        # 同步沉淀带 source_character_id 与低可信标签的传闻事实（独立 SAVEPOINT 隔离，失败不污染外层主事务）
        if created is not None and hasattr(self.session, "execute") and hasattr(self.session, "add"):
            try:
                from src.memory.fact_ledger_service import CharacterFactService

                if hasattr(self.session, "begin_nested"):
                    async with self.session.begin_nested():
                        await CharacterFactService(self.session).upsert_fact(
                            character_id,
                            subject=str(friend_name),
                            predicate="邻里传闻",
                            content=snippet,
                            trust_level=TrustLevel.GOSSIP_HEARSAY.value,
                            source_character_id=source.character_id,
                        )
                else:
                    await CharacterFactService(self.session).upsert_fact(
                        character_id,
                        subject=str(friend_name),
                        predicate="邻里传闻",
                        content=snippet,
                        trust_level=TrustLevel.GOSSIP_HEARSAY.value,
                        source_character_id=source.character_id,
                    )
            except Exception as exc:
                logger.debug("gossip_fact_ledger_sync_skipped", error=str(exc))
        return created
