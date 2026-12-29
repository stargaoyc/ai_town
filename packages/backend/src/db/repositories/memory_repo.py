"""记忆 Repository（SQLAlchemy 2.0 ORM + pgvector 混合检索）。

memory_episodes 按 character_id 分为 16 个 HASH 分区，单角色查询触发分区裁剪；
HNSW 索引创建在父表并自动传播到各子分区。
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.config import settings
from src.db.models import MemoryEpisode
from src.db.repositories.base import BaseRepository

logger = get_logger()

# 混合排序公式：语义相似度 + 重要性 + 高频召回抗衰减加成 + 指数时间衰减（25% 保底，钳制时钟回拨）
_HYBRID_SCORE_SQL = (
    "(sim_score * 0.6 + importance * 0.25 + LEAST(0.15, LN(1 + COALESCE(access_count, 0)) * 0.05))"
    " * (0.25 + 0.75 * exp(- GREATEST(0,"
    " EXTRACT(EPOCH FROM (now() - timestamp)) / 86400.0) / 30.0))"
)

# Reciprocal Rank Fusion 常数（标准 k=60）
_RRF_K = 60.0


class MemoryRepository(BaseRepository[MemoryEpisode]):
    """记忆 Repository - ORM + 原生 SQL 混合策略"""

    def __init__(self, session: AsyncSession):
        super().__init__(session, MemoryEpisode)

    async def add(self, obj: MemoryEpisode) -> MemoryEpisode:
        """添加记忆（ORM）

        ⚠️ 新增记忆时 materialized=false，embedding=NULL。
        embedding 由异步 worker 批量生成，不阻塞 Tick 循环。

        引用完整性由数据库外键保证（character_id REFERENCES characters.id ON DELETE CASCADE）。
        """
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def recent(self, character_id: UUID, limit: int = 50) -> list[MemoryEpisode]:
        """获取角色最近非重复记忆（ORM，按时间倒序）"""
        stmt = (
            select(MemoryEpisode)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.is_duplicate.is_(False),
            )
            .order_by(MemoryEpisode.timestamp.desc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def search_shared_with(
        self,
        character_id: UUID,
        other_id: UUID,
        limit: int = 8,
    ) -> list[MemoryEpisode]:
        """检索与另一角色共同经历的记忆（related_characters 含对方）

        结构化相遇升级（"关系记忆注入"）：chat_with 对话上下文注入双方历史
        共同经历，实现「还记得上次…」。GIN 索引 idx_mem_related 覆盖
        related_characters 的 @> 查询（仅本角色分区内，无跨分区扫描）。
        按时间倒序取最近共同经历。
        """
        stmt = (
            select(MemoryEpisode)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.is_duplicate.is_(False),
                MemoryEpisode.related_characters.contains([other_id]),
            )
            .order_by(MemoryEpisode.timestamp.desc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def search_shared_with_any(
        self,
        character_id: UUID,
        other_ids: Sequence[UUID],
        limit: int = 8,
    ) -> list[MemoryEpisode]:
        """多智能体轻图 1-hop 召回：按 GIN 索引 overlap 查询与当前任意同场角色相关的历史共同记忆。"""
        unique_ids = list(dict.fromkeys(other_ids))
        if not unique_ids:
            return []
        stmt = (
            select(MemoryEpisode)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.is_duplicate.is_(False),
                MemoryEpisode.related_characters.overlap(unique_ids),
            )
            .order_by(MemoryEpisode.importance.desc(), MemoryEpisode.timestamp.desc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def get_by_character_and_time_range(
        self,
        character_id: UUID,
        start_date: datetime,
        end_date: datetime,
        limit: int = 100,
        *,
        newest_first: bool = False,
    ) -> list[MemoryEpisode]:
        """获取角色在指定时间范围内的记忆（默认按时间正序；newest_first=True 时截取最新 limit 条后仍按时间正序返回）。

        用于日记生成、睡时认知整合等需要按时间段聚合记忆的场景。

        Args:
            character_id: 角色 ID
            start_date: 起始时间（包含）
            end_date: 结束时间（包含）
            limit: 返回数量上限
            newest_first: 为 True 时优先保留窗口内最新的 limit 条（防大窗口截断近期经历）
        """
        order_col = MemoryEpisode.timestamp.desc() if newest_first else MemoryEpisode.timestamp.asc()
        stmt = (
            select(MemoryEpisode)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.is_duplicate.is_(False),
                MemoryEpisode.timestamp >= start_date,
                MemoryEpisode.timestamp <= end_date,
            )
            .order_by(order_col)
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        rows = list(result.scalars())
        if newest_first:
            rows.reverse()
        return rows

    async def count_unreflected(self, character_id: UUID) -> int:
        """统计角色未反思且非重复的记忆数（利用 idx_mem_unreflected 部分索引）。"""
        stmt = (
            select(func.count())
            .select_from(MemoryEpisode)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.is_reflected.is_(False),
                MemoryEpisode.is_duplicate.is_(False),
            )
        )
        result = await self.session.execute(stmt)
        return int(result.scalar_one())

    async def fetch_unreflected(self, character_id: UUID, limit: int = 20) -> list[MemoryEpisode]:
        """获取角色未反思的记忆（重要性降序优先，时间升序次之）

        此前纯时间正序 FIFO，池窗口固定 30 条会截断跨月长程主题——
        高重要性旧事件先入池，保证跨期归纳不被近期流水淹没。
        利用 idx_mem_unreflected 部分索引加速查询。
        """
        stmt = (
            select(MemoryEpisode)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.is_reflected.is_(False),
                MemoryEpisode.is_duplicate.is_(False),
            )
            .order_by(MemoryEpisode.importance.desc(), MemoryEpisode.timestamp.asc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def find_paraphrase_duplicate(
        self,
        character_id: UUID,
        embedding: list[float],
        before_ts: datetime,
        window_hours: int = 24,
        similarity_threshold: float = 0.95,
    ) -> bool:
        """向量化阶段语义去重：利用 HNSW 有序 Top-1 查询比对同角色近窗口记忆余弦距离。"""
        if not embedding:
            return False
        since = before_ts - timedelta(hours=window_hours)
        vec_str = "[" + ",".join(str(v) for v in embedding) + "]"
        distance_limit = 1.0 - similarity_threshold
        connection = await self.session.connection()
        raw_conn = await connection.get_raw_connection()
        dbapi_conn = raw_conn.driver_connection
        assert dbapi_conn is not None
        row = await dbapi_conn.fetchrow(
            """
            SELECT id, (embedding <=> $4::halfvec) AS dist FROM memory_episodes
            WHERE character_id = $1
              AND materialized = TRUE
              AND is_duplicate = FALSE
              AND embedding IS NOT NULL
              AND timestamp >= $2
              AND timestamp <= $3
            ORDER BY embedding <=> $4::halfvec
            LIMIT 1
            """,
            character_id,
            since,
            before_ts,
            vec_str,
        )
        if row is None:
            return False
        return float(row["dist"]) <= distance_limit

    async def mark_duplicate(self, episode_id: UUID, character_id: UUID) -> None:
        """标记为重复记忆：不保存向量并置位 materialized 与 is_reflected。"""
        stmt = (
            update(MemoryEpisode)
            .where(MemoryEpisode.id == episode_id, MemoryEpisode.character_id == character_id)
            .values(is_duplicate=True, is_reflected=True, materialized=True, embedding=None)
        )
        await self.session.execute(stmt)
        await self.session.flush()
        logger.info("memory_marked_duplicate", episode_id=str(episode_id))

    async def fetch_recent_gossip(self, character_id: UUID, hours: int = 24, limit: int = 2) -> list[str]:
        """取角色最近听说的传闻内容（供决策 Prompt 社交话题提示）"""
        cutoff = datetime.now(UTC) - timedelta(hours=hours)
        stmt = (
            select(MemoryEpisode.content)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.source_type == "gossip",
                MemoryEpisode.timestamp >= cutoff,
            )
            .order_by(MemoryEpisode.timestamp.desc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return [row[0] for row in result.all()]

    # 分级保留阈值的唯一实现，供压缩筛选与阶段二清理共享
    @staticmethod
    def retention_tier_conditions(
        low_cutoff: datetime,
        mid_cutoff: datetime,
    ) -> tuple[Any, Any]:
        """返回 (低档条件, 中档条件)；importance >= permanent 或高频召回热点记忆永久保留。"""
        permanent = settings.memory_retention_permanent_importance
        hot_threshold = settings.memory_hot_access_threshold
        low_conds: list[Any] = [
            MemoryEpisode.importance <= 3,
            MemoryEpisode.timestamp < low_cutoff,
            MemoryEpisode.source_type != "archive",
        ]
        mid_conds: list[Any] = [
            MemoryEpisode.importance >= 4,
            MemoryEpisode.importance < permanent,
            MemoryEpisode.timestamp < mid_cutoff,
            MemoryEpisode.source_type != "archive",
        ]
        if hot_threshold > 0:
            not_hot = MemoryEpisode.access_count < hot_threshold
            low_conds.append(not_hot)
            mid_conds.append(not_hot)
        return and_(*low_conds), and_(*mid_conds)

    async def fetch_retention_candidates(
        self,
        low_cutoff: datetime,
        mid_cutoff: datetime,
        limit: int = 300,
    ) -> list[MemoryEpisode]:
        """拉取达到保留期限的待压缩归档记忆（跳过已归档行与永久保留档）。"""
        low_tier, mid_tier = self.retention_tier_conditions(low_cutoff, mid_cutoff)
        stmt = select(MemoryEpisode).where(or_(low_tier, mid_tier)).order_by(MemoryEpisode.timestamp.asc()).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def delete_by_ids(self, episode_ids: list[UUID], *, character_id: UUID | None = None) -> None:
        """按 ID 批量删除记忆（传入 character_id 时触发 16 HASH 分区裁剪）。"""
        if not episode_ids:
            return
        stmt = delete(MemoryEpisode).where(MemoryEpisode.id.in_(episode_ids))
        if character_id is not None:
            stmt = stmt.where(MemoryEpisode.character_id == character_id)
        await self.session.execute(stmt)
        await self.session.flush()

    async def mark_reflected(self, episode_ids: list[UUID], *, character_id: UUID | None = None) -> None:
        """将指定记忆批量标记为已反思（传入 character_id 时触发 16 HASH 分区裁剪）。"""
        if not episode_ids:
            return
        stmt = update(MemoryEpisode).where(MemoryEpisode.id.in_(episode_ids))
        if character_id is not None:
            stmt = stmt.where(MemoryEpisode.character_id == character_id)
        await self.session.execute(stmt.values(is_reflected=True))
        await self.session.flush()
        logger.info("memory_marked_reflected", count=len(episode_ids))

    async def exists_recent_duplicate(
        self,
        character_id: UUID,
        normalized_content: str,
        hours: int = 24,
    ) -> bool:
        """检查近窗口内是否存在空白归一化后相同的精确重复记忆（语义去重由 EmbeddingWorker 完成）。"""
        cutoff = datetime.now(UTC) - timedelta(hours=hours)
        stmt = (
            select(MemoryEpisode.id)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.timestamp >= cutoff,
                func.trim(func.regexp_replace(MemoryEpisode.content, r"\s+", " ", "g")) == normalized_content,
            )
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def fetch_unmaterialized(self, limit: int = 100) -> list[MemoryEpisode]:
        """拉取待向量化记忆（供 EmbeddingWorker 异步处理，排除已熔断及退避期内的记录）。"""
        from datetime import datetime

        now = datetime.now(UTC)
        stmt = (
            select(MemoryEpisode)
            .where(
                MemoryEpisode.materialized.is_(False),
                MemoryEpisode.fail_count < 5,  # 跳过熔断记忆
                # 仅拉取未失败过或已到退避重试时刻的记录
                (MemoryEpisode.next_retry_at.is_(None)) | (MemoryEpisode.next_retry_at <= now),
            )
            .order_by(MemoryEpisode.timestamp)
            .limit(limit)
            .with_for_update(skip_locked=True)  # 跳过被锁的行，避免 worker 竞争
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def claim_unmaterialized(
        self,
        limit: int = 100,
        *,
        lease_seconds: int = 120,
    ) -> list[MemoryEpisode]:
        """短事务租约认领未向量化记忆（SKIP LOCKED + 写入临时租约 next_retry_at），供事务外调用 Embedding API。"""
        from datetime import datetime

        episodes = await self.fetch_unmaterialized(limit=limit)
        if not episodes:
            return []
        lease_until = datetime.now(UTC) + timedelta(seconds=max(10, lease_seconds))
        ep_ids = [ep.id for ep in episodes]
        char_ids = list({ep.character_id for ep in episodes})
        # 单条批量 UPDATE（携带分区键 character_id 触发分区裁剪，N 次 SQL 往返收敛为 1 次）
        await self.session.execute(
            update(MemoryEpisode)
            .where(MemoryEpisode.character_id.in_(char_ids), MemoryEpisode.id.in_(ep_ids))
            .values(next_retry_at=lease_until)
        )
        await self.session.flush()
        return episodes

    async def update_embedding(
        self,
        episode_id: UUID,
        character_id: UUID,
        embedding: list[float],
    ) -> None:
        """更新记忆的向量并标记为已 materialize

        成功时清空 fail_count、last_error、next_retry_at。

        Args:
            episode_id: 记忆 ID
            character_id: 角色 ID（分区键，必须提供）
            embedding: 向量
        """
        stmt = (
            update(MemoryEpisode)
            .where(
                MemoryEpisode.id == episode_id,
                MemoryEpisode.character_id == character_id,
            )
            .values(
                embedding=embedding,
                materialized=True,
                fail_count=0,  # 成功后清空失败计数
                last_error=None,
                next_retry_at=None,
            )
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def mark_embedding_failed(
        self,
        episode_id: UUID,
        character_id: UUID,
        error: str,
    ) -> None:
        """标记向量化失败并计算指数退避重试时间（累计 5 次后熔断跳过）。

        累加 fail_count，记录 last_error（截断 1000 字），
        并根据 fail_count 设置 next_retry_at（指数退避）。
        达到最大重试次数（5）后，由 fetch_unmaterialized 自动过滤。

        退避策略：
            retry 1 → 60s 后
            retry 2 → 180s 后
            retry 3 → 600s 后
            retry 4 → 1800s 后
            retry 5 → 熔断（不再重试）

        Args:
            episode_id: 记忆 ID
            character_id: 角色 ID（分区键，必须提供）
            error: 错误信息
        """
        from datetime import datetime, timedelta

        # 指数退避表（秒）：fail_count 累加后的值 → 等待秒数
        backoff_seconds = {1: 60, 2: 180, 3: 600, 4: 1800}

        truncated_error = error[:1000] if error else "unknown error"

        # 先读取当前 fail_count 以计算 next_retry_at（若期间已被并发删除则安全返回，防 NoResultFound 炸毁整批）
        stmt_select = select(MemoryEpisode.fail_count).where(
            MemoryEpisode.id == episode_id,
            MemoryEpisode.character_id == character_id,
        )
        result = await self.session.execute(stmt_select)
        current_fail_count = result.scalar_one_or_none()
        if current_fail_count is None:
            logger.info(
                "embedding_mark_failed_row_missing",
                episode_id=str(episode_id),
                character_id=str(character_id),
            )
            return

        new_fail_count = current_fail_count + 1
        wait_seconds = backoff_seconds.get(new_fail_count, 0)
        next_retry = datetime.now(UTC) + timedelta(seconds=wait_seconds) if wait_seconds > 0 else None

        stmt = (
            update(MemoryEpisode)
            .where(
                MemoryEpisode.id == episode_id,
                MemoryEpisode.character_id == character_id,
            )
            .values(
                fail_count=new_fail_count,
                last_error=truncated_error,
                next_retry_at=next_retry,
            )
        )
        await self.session.execute(stmt)
        await self.session.flush()
        logger.warning(
            "embedding_marked_failed",
            episode_id=str(episode_id),
            character_id=str(character_id),
            error=truncated_error[:200],
            fail_count=new_fail_count,
            next_retry_at=next_retry.isoformat() if next_retry else None,
            circuit_broken=new_fail_count >= 5,
        )

    @staticmethod
    def _lexical_overlap(query_text: str, content: str) -> float:
        """中英文通用的轻量词元/双字重叠度，用于 RRF 融合补充专有名词召回。"""
        q = query_text.strip().lower()
        c = content.strip().lower()
        if not q or not c:
            return 0.0
        q_grams = {q[i : i + 2] for i in range(len(q) - 1)} if len(q) > 1 else {q}
        c_grams = {c[i : i + 2] for i in range(len(c) - 1)} if len(c) > 1 else {c}
        if not q_grams:
            return 0.0
        return len(q_grams & c_grams) / len(q_grams)

    @staticmethod
    def _entity_overlap_count(row: dict[str, Any], entity_id_strs: set[str]) -> int:
        """统计候选记忆的 related_characters 与当前关注实体集合的命中数量。"""
        if not entity_id_strs:
            return 0
        raw_related = row.get("related_characters")
        if not raw_related:
            return 0
        return sum(1 for item in raw_related if str(item) in entity_id_strs)

    @classmethod
    def rerank_with_rrf(
        cls,
        candidates: list[dict[str, Any]],
        query_text: str | None,
        top_k: int,
        *,
        entity_ids: Sequence[UUID | str] | None = None,
        co_present_character_ids: Sequence[UUID | str] | None = None,
    ) -> list[dict[str, Any]]:
        """多智能体轻图四信号 RRF：语义混合秩 + 词汇重叠秩 + 实体/同场角色轻图跳边加权信号（G-Memory / MAGMA）。"""
        if not candidates:
            return []
        has_text = bool(query_text and query_text.strip())
        co_present_set = {str(cid) for cid in (co_present_character_ids or ()) if cid is not None}
        entity_set = {str(eid) for eid in (entity_ids or ()) if eid is not None} | co_present_set
        has_entities = bool(entity_set)
        if not has_text and not has_entities:
            return candidates[:top_k]

        semantic_rank = {id(row): rank for rank, row in enumerate(candidates, start=1)}

        lexical_rank: dict[int, int] = {}
        if has_text and query_text is not None:
            lexical_scores = {
                id(row): cls._lexical_overlap(query_text, str(row.get("content", ""))) for row in candidates
            }
            # 仅对存在真实词汇重叠的候选分配词汇倒排秩（零重叠条目不获得词汇加分）
            lexical_hits = sorted(
                (r for r in candidates if lexical_scores[id(r)] > 0.0),
                key=lambda r: lexical_scores[id(r)],
                reverse=True,
            )
            lexical_rank = {id(row): rank for rank, row in enumerate(lexical_hits, start=1)}

        entity_rank: dict[int, int] = {}
        co_present_hits: dict[int, int] = {}
        if has_entities:
            entity_scores = {id(row): cls._entity_overlap_count(row, entity_set) for row in candidates}
            if co_present_set:
                co_present_hits = {id(row): cls._entity_overlap_count(row, co_present_set) for row in candidates}
            entity_hits = sorted(
                (r for r in candidates if entity_scores[id(r)] > 0),
                key=lambda r: (
                    co_present_hits.get(id(r), 0),
                    entity_scores[id(r)],
                    float(r.get("importance") or 0),
                    -semantic_rank[id(r)],
                ),
                reverse=True,
            )
            entity_rank = {id(row): rank for rank, row in enumerate(entity_hits, start=1)}

        # 当存在明确同场邻里（co_present_character_ids）时，提升轻图跳边信号权重以优先唤醒共同往事
        if has_text and has_entities:
            w_sem, w_lex, w_ent = (0.48, 0.22, 0.30) if co_present_set else (0.55, 0.25, 0.20)
        elif has_text:
            w_sem, w_lex, w_ent = 0.70, 0.30, 0.0
        else:
            w_sem, w_lex, w_ent = (0.65, 0.0, 0.35) if co_present_set else (0.75, 0.0, 0.25)

        def _rrf_score(row: dict[str, Any]) -> float:
            rid = id(row)
            score = w_sem / (_RRF_K + semantic_rank[rid])
            if rid in lexical_rank:
                score += w_lex / (_RRF_K + lexical_rank[rid])
            if rid in entity_rank:
                # 多位同场角色同时命中的共同群聚记忆给予额外轻图边增益（上限 1.35x）
                hop_boost = 1.0 + min(0.35, 0.15 * max(0, co_present_hits.get(rid, 0) - 1))
                score += (w_ent * hop_boost) / (_RRF_K + entity_rank[rid])
            return score

        fused = sorted(candidates, key=_rrf_score, reverse=True)
        return fused[:top_k]

    async def record_access(self, character_id: UUID, episode_ids: list[UUID]) -> None:
        """更新被检索召回记忆的引用计数与最近访问时间，支持高频记忆抗衰减。"""
        if not episode_ids:
            return
        stmt = (
            update(MemoryEpisode)
            .where(
                MemoryEpisode.character_id == character_id,
                MemoryEpisode.id.in_(episode_ids),
            )
            .values(
                access_count=MemoryEpisode.access_count + 1,
                last_accessed_at=datetime.now(UTC),
            )
        )
        await self.session.execute(stmt)

    async def search_hybrid(
        self,
        character_id: UUID,
        query_vec: list[float],
        top_k: int = 10,
        *,
        query_text: str | None = None,
        entity_ids: Sequence[UUID | str] | None = None,
        co_present_character_ids: Sequence[UUID | str] | None = None,
    ) -> list[dict[str, Any]]:
        """多智能体轻图混合检索：单分区 HNSW 向量召回 + 同场角色 1-hop GIN 共同记忆召回 + 轻图加权 RRF 重排。"""
        if not query_vec:
            return []
        connection = await self.session.connection()
        raw_conn = await connection.get_raw_connection()
        dbapi_conn = raw_conn.driver_connection
        assert dbapi_conn is not None

        await dbapi_conn.execute(f"SET LOCAL hnsw.ef_search = {int(settings.hnsw_ef_search)}")

        pool_limit = top_k * settings.retrieval_candidate_multiplier
        merged_graph_ids: list[UUID] = []
        seen_gid: set[UUID] = set()
        for raw_id in (*(entity_ids or ()), *(co_present_character_ids or ())):
            try:
                parsed_gid = raw_id if isinstance(raw_id, UUID) else UUID(str(raw_id))
            except (ValueError, TypeError):
                continue
            if parsed_gid not in seen_gid:
                seen_gid.add(parsed_gid)
                merged_graph_ids.append(parsed_gid)

        use_rrf = bool((query_text and query_text.strip()) or entity_ids or co_present_character_ids)
        fetch_limit = pool_limit if use_rrf else top_k
        query_sql = f"""
            WITH candidates AS (
                SELECT id, content, importance, timestamp, source_type, is_reflected,
                       related_characters,
                       COALESCE(access_count, 0) AS access_count,
                       1 - (embedding <=> $2::halfvec) AS sim_score
                FROM memory_episodes
                WHERE character_id = $1 AND materialized = TRUE
                  AND is_duplicate = FALSE AND embedding IS NOT NULL
                ORDER BY embedding <=> $2::halfvec
                LIMIT $3
            )
            SELECT id, content, importance, timestamp, source_type, is_reflected,
                   related_characters, sim_score,
                   {_HYBRID_SCORE_SQL} AS final_score
            FROM candidates
            ORDER BY final_score DESC
            LIMIT $4
        """
        vec_str = "[" + ",".join(str(v) for v in query_vec) + "]"
        result = await dbapi_conn.fetch(
            query_sql,
            character_id,
            vec_str,
            pool_limit,
            fetch_limit,
        )
        rows = [dict(row) for row in result]

        # G-Memory 轻图 1-hop 补充召回：同场老友的共同经历即便纯向量距离未进前 pool_limit，
        # 也经 GIN 索引补入 RRF 候选池，避免“老友重逢聊旧事”被纯语义初筛漏掉
        if merged_graph_ids:
            try:
                existing_row_ids = {str(r.get("id")) for r in rows if r.get("id") is not None}
                graph_sql = f"""
                    WITH candidates AS (
                        SELECT id, content, importance, timestamp, source_type, is_reflected,
                               related_characters,
                               COALESCE(access_count, 0) AS access_count,
                               CASE
                                   WHEN embedding IS NOT NULL THEN 1 - (embedding <=> $2::halfvec)
                                   ELSE 0.35
                               END AS sim_score
                        FROM memory_episodes
                        WHERE character_id = $1
                          AND is_duplicate = FALSE
                          AND related_characters && $3::uuid[]
                        ORDER BY importance DESC, timestamp DESC
                        LIMIT $4
                    )
                    SELECT id, content, importance, timestamp, source_type, is_reflected,
                           related_characters, sim_score,
                           {_HYBRID_SCORE_SQL} AS final_score
                    FROM candidates
                    ORDER BY final_score DESC
                """
                graph_rows = await dbapi_conn.fetch(
                    graph_sql,
                    character_id,
                    vec_str,
                    merged_graph_ids,
                    max(4, top_k),
                )
                for grow in graph_rows or []:
                    gdict = dict(grow)
                    gid_str = str(gdict.get("id"))
                    if gid_str not in existing_row_ids:
                        existing_row_ids.add(gid_str)
                        rows.append(gdict)
            except Exception as exc:
                logger.debug("memory_graph_hop_recall_skipped", character_id=str(character_id), error=str(exc))

        if use_rrf:
            rows = self.rerank_with_rrf(
                rows,
                query_text,
                top_k,
                entity_ids=entity_ids,
                co_present_character_ids=co_present_character_ids,
            )
        if rows:
            try:
                hit_ids = [row["id"] for row in rows if row.get("id") is not None]
                if hit_ids:
                    if hasattr(self.session, "begin_nested"):
                        # 独立 SAVEPOINT 隔离引用计数更新：失败时仅回滚子事务，避免污染外层只读/写事务
                        async with self.session.begin_nested():
                            await self.record_access(character_id, hit_ids)
                    else:
                        await self.record_access(character_id, hit_ids)
            except Exception as exc:
                logger.debug("memory_record_access_failed", error=str(exc))
        logger.info(
            "memory_search_hybrid",
            character_id=str(character_id),
            top_k=top_k,
            returned=len(rows),
        )
        return rows

    async def search_hybrid_global(
        self,
        query_vec: list[float],
        top_k: int = 10,
        *,
        allow_cross_character: bool,
        query_text: str | None = None,
    ) -> list[dict[str, Any]]:
        """跨角色全局混合检索（无 character_id 谓词，探测全部 HASH 分区，支持可选 RRF 词汇重排）。"""
        if not allow_cross_character:
            raise ValueError("allow_cross_character must be True for global memory search")
        if not query_vec:
            return []
        connection = await self.session.connection()
        raw_conn = await connection.get_raw_connection()
        dbapi_conn = raw_conn.driver_connection
        assert dbapi_conn is not None

        await dbapi_conn.execute(f"SET LOCAL hnsw.ef_search = {int(settings.hnsw_ef_search)}")

        pool_limit = top_k * settings.retrieval_candidate_multiplier
        fetch_limit = pool_limit if query_text else top_k
        query_sql = f"""
            WITH candidates AS (
                SELECT m.id, m.character_id, c.name AS character_name,
                       m.content, m.importance, m.timestamp, m.source_type, m.is_reflected,
                       COALESCE(m.access_count, 0) AS access_count,
                       1 - (m.embedding <=> $1::halfvec) AS sim_score
                FROM memory_episodes m
                JOIN characters c ON c.id = m.character_id
                WHERE m.materialized = TRUE AND m.is_duplicate = FALSE
                  AND m.embedding IS NOT NULL
                ORDER BY m.embedding <=> $1::halfvec
                LIMIT $2
            )
            SELECT id, character_id, character_name, content, importance,
                   timestamp, source_type, is_reflected, sim_score,
                   {_HYBRID_SCORE_SQL} AS final_score
            FROM candidates
            ORDER BY final_score DESC
            LIMIT $3
        """
        vec_str = "[" + ",".join(str(v) for v in query_vec) + "]"
        result = await dbapi_conn.fetch(
            query_sql,
            vec_str,
            pool_limit,
            fetch_limit,
        )
        rows = [dict(row) for row in result]
        if query_text:
            rows = self.rerank_with_rrf(rows, query_text, top_k)
        logger.info("memory_search_hybrid_global", top_k=top_k, returned=len(rows))
        return rows
