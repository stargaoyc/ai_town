"""记忆混合向量检索与多信号 RRF 重排 Mixin。

基于 PostgreSQL 18 + pgvector `halfvec` HNSW 索引执行单分区或跨分区召回，
并融合语义混合得分、词法双字重叠与同场角色 1-hop GIN 共同经历信号。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any
from uuid import UUID

from structlog import get_logger

from src.config import settings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

# 混合排序公式：语义相似度 + 重要性 + 高频召回抗衰减加成 + 指数时间衰减（25% 保底，钳制时钟回拨）
_HYBRID_SCORE_SQL = (
    "(sim_score * 0.6 + importance * 0.25 + LEAST(0.15, LN(1 + COALESCE(access_count, 0)) * 0.05))"
    " * (0.25 + 0.75 * exp(- GREATEST(0,"
    " EXTRACT(EPOCH FROM (now() - timestamp)) / 86400.0) / 30.0))"
)

# Reciprocal Rank Fusion 常数（标准 k=60）
_RRF_K = 60.0


class MemorySearchMixin:
    """记忆混合向量检索与 RRF 重排能力 Mixin。"""

    session: AsyncSession

    if TYPE_CHECKING:

        async def record_access(self, character_id: UUID, episode_ids: list[UUID]) -> None: ...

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
        """多智能体轻图四信号 RRF：语义混合秩 + 词汇重叠秩 + 实体/同场角色轻图跳边加权信号。"""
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
        if dbapi_conn is None:
            raise RuntimeError("AsyncPG driver connection unavailable")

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

        # 轻图 1-hop 补充召回：同场老友的共同经历即便纯向量距离未进前 pool_limit，
        # 也经 GIN 索引补入 RRF 候选池，避免共同往事被纯语义初筛遗漏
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
                        # 独立 SAVEPOINT 隔离引用计数更新：失败时仅回滚子事务，避免污染外层事务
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
        if dbapi_conn is None:
            raise RuntimeError("AsyncPG driver connection unavailable")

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
