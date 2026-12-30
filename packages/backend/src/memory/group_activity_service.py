"""群活动持久化服务。

为同场景临时聚会的所有参与者写入共同经历记忆（`related_characters` 互指），
并按每对每日配额小幅加固两两关系（+2，上限 100）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import case, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.db.models import Relation
from src.memory.episode_service import EpisodeService
from src.modules.relation.graph import RelationGraph

logger = get_logger(__name__)

_RELATION_BOOST = 2
_NARRATIVE_IN_MEMORY_MAX_CHARS = 150
# 每对角色的群活动好感加成日限额：反复同场不再机械刷好感，
# 25h TTL 覆盖跨日边界
_PAIR_BOOST_TTL_SECONDS = 25 * 3600


class GroupActivityService:
    """把一次群活动的叙事落成全体参与者的共同经历与关系加固"""

    def __init__(self, session: AsyncSession, episode_service: EpisodeService):
        self.session = session
        self.episode_service = episode_service
        self._pending_redis_updates: list[tuple[str, dict[str, str], int]] = []
        self._pending_budget_keys: list[str] = []

    async def persist(
        self,
        *,
        initiator_id: UUID,
        participants: list[dict[str, Any]],
        location: str,
        narrative: str,
        importance: int = 6,
        redis: Any | None = None,
        defer_redis: bool = False,
    ) -> int:
        """为每个参与者写共同经历记忆并两两加固关系

        Args:
            participants: [{"id": "<UUID 字符串>", "name": "<名字>"}, ...]（含发起者）
            narrative: 集体活动叙事（LLM 生成或模板回退）
            redis: 传入时启用每对每日加成限额
            defer_redis: 为 True 时仅暂存 Redis 关系缓存更新，待外层 PG 事务提交后调用
                `flush_pending_redis(redis)` 统一刷新，杜绝回滚产生幽灵缓存。

        Returns:
            写入的记忆条数（参与者数；个别被去重跳过时更少）
        """
        self._pending_redis_updates = []
        self._pending_budget_keys = []
        # 按角色 ID 去重，防止重复参与者导致重复记忆或 (a, a) 自环关系写入
        deduped_participants: list[dict[str, Any]] = []
        seen_pids: set[str] = set()
        for participant in participants:
            pid_str = str(participant.get("id") or "").strip()
            if not pid_str or pid_str in seen_pids:
                continue
            seen_pids.add(pid_str)
            deduped_participants.append(participant)
        participants = deduped_participants
        written = 0
        for participant in participants:
            pid = UUID(participant["id"])
            others = [p for p in participants if p["id"] != participant["id"]]
            others_ids = [UUID(p["id"]) for p in others]
            others_names = "、".join(p["name"] for p in others)
            content = (
                f"和{others_names}在{location}一起聚会：{narrative[:_NARRATIVE_IN_MEMORY_MAX_CHARS]}"
                if others
                else f"在{location}独自待了一会儿：{narrative[:_NARRATIVE_IN_MEMORY_MAX_CHARS]}"
            )
            episode = await self.episode_service.create_episode(
                pid,
                content,
                action_id="group_activity",
                location=location,
                importance=importance,
                related_characters=others_ids,
            )
            if episode is not None:
                written += 1

        await self._boost_relations(participants, redis=redis, defer_redis=defer_redis)
        # 不在此处 commit：调用方持有会话生命周期
        # （引擎经 db.session 退出自动提交；测试用回滚隔离）
        logger.info(
            "group_activity_persisted",
            initiator=str(initiator_id),
            participants=len(participants),
            memories_written=written,
        )
        return written

    async def flush_pending_redis(self, redis: Any | None) -> int:
        """在 PG 主事务提交成功后统一刷新暂存的 Redis 关系缓存与当日配额标记（单次 pipeline，防回滚白烧配额）。"""
        pending = list(self._pending_redis_updates)
        budget_keys = list(self._pending_budget_keys)
        self._pending_redis_updates.clear()
        self._pending_budget_keys.clear()
        if redis is None or (not pending and not budget_keys):
            return 0
        if hasattr(redis, "pipeline"):
            try:
                pipe = redis.pipeline(transaction=False)
                for bkey in budget_keys:
                    pipe.set(bkey, "1", nx=True, ex=_PAIR_BOOST_TTL_SECONDS)
                for rel_key, mapping, ttl in pending:
                    pipe.hset(rel_key, mapping=mapping)
                    pipe.expire(rel_key, ttl)
                await pipe.execute()
                return len(pending)
            except Exception as exc:
                logger.warning("group_activity_redis_cache_pipeline_failed", count=len(pending), error=str(exc))
                return 0
        for bkey in budget_keys:
            try:
                await redis.set(bkey, "1", nx=True, ex=_PAIR_BOOST_TTL_SECONDS)
            except Exception as exc:
                logger.warning("group_activity_budget_mark_failed", key=bkey, error=str(exc))
        flushed = 0
        for rel_key, mapping, ttl in pending:
            try:
                await redis.hset(rel_key, mapping=mapping)
                await redis.expire(rel_key, ttl)
                flushed += 1
            except Exception as exc:
                logger.warning("group_activity_redis_cache_flush_failed", key=rel_key, error=str(exc))
        return flushed

    async def _boost_relations(
        self,
        participants: list[dict[str, Any]],
        redis: Any | None = None,
        *,
        defer_redis: bool = False,
    ) -> None:
        """两两关系 +2（上限 100）：单次批量预取现有关系消除 N² 查询，defer_redis 时延后配额记账至提交后。"""
        ids = [p["id"] for p in participants]
        now = datetime.now(UTC)
        directed_pairs: list[tuple[UUID, UUID]] = []
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a, b = UUID(ids[i]), UUID(ids[j])
                if a == b:
                    continue
                directed_pairs.append((a, b))
                directed_pairs.append((b, a))
        if not directed_pairs:
            return

        # 1. 筛选当日未用完配额的有向边（defer_redis=True 时仅只读检查，真正 SET NX 延后至 PG 提交后）
        day = now.strftime("%Y%m%d")
        eligible_pairs: list[tuple[UUID, UUID]] = []
        if redis is None:
            eligible_pairs = directed_pairs
        elif defer_redis:
            budget_keys = [self._pair_boost_key(src, dst, day) for src, dst in directed_pairs]
            occupied_flags = await self._check_pair_boost_occupied(redis, budget_keys)
            for (src, dst), bkey, occupied in zip(directed_pairs, budget_keys, occupied_flags, strict=True):
                if occupied:
                    logger.debug("group_activity_pair_boost_capped", src=str(src), dst=str(dst))
                    continue
                eligible_pairs.append((src, dst))
                self._pending_budget_keys.append(bkey)
        else:
            for src, dst in directed_pairs:
                if not await self._acquire_pair_boost_budget(redis, src, dst):
                    logger.debug("group_activity_pair_boost_capped", src=str(src), dst=str(dst))
                    continue
                eligible_pairs.append((src, dst))

        if not eligible_pairs:
            return

        # 2. 单次批量预取全部目标有向边现有强度与备注（兼容仅实现 .first() 的轻量单测替身）
        existing_map: dict[tuple[UUID, UUID], tuple[int, str]] | None = None
        prefetch_res = await self.session.execute(
            select(Relation.character_id, Relation.target_id, Relation.strength, Relation.notes).where(
                tuple_(Relation.character_id, Relation.target_id).in_(eligible_pairs)
            )
        )
        if hasattr(prefetch_res, "all"):
            existing_map = {(r[0], r[1]): (int(r[2]), str(r[3] or "")) for r in prefetch_res.all() if len(r) >= 4}

        for src, dst in eligible_pairs:
            existing_pair: tuple[int, str] | None
            if existing_map is not None:
                existing_pair = existing_map.get((src, dst))
            else:
                row = (
                    await self.session.execute(
                        select(Relation.strength, Relation.notes).where(
                            Relation.character_id == src, Relation.target_id == dst
                        )
                    )
                ).first()
                existing_pair = (int(row[0]), str(row[1] or "")) if row is not None else None

            existing_notes = ""
            if existing_pair is None:
                new_strength = min(100, 20 + _RELATION_BOOST)
                new_type = self._tier_for_strength(new_strength)
                # 并发冲突时在数据库侧原子累加而非硬覆写为 22，防止并发已升级的高关系被降级回退
                conflict_strength = func.least(100, Relation.strength + _RELATION_BOOST)
                conflict_type = case(
                    (conflict_strength >= 90, "best_friend"),
                    (conflict_strength >= 70, "close_friend"),
                    (conflict_strength >= 40, "friend"),
                    (conflict_strength >= 20, "acquaintance"),
                    else_="stranger",
                )
                upsert = (
                    pg_insert(Relation)
                    .values(
                        character_id=src,
                        target_id=dst,
                        strength=new_strength,
                        relationship_type=new_type,
                        last_interaction_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[Relation.character_id, Relation.target_id],
                        set_={
                            "strength": conflict_strength,
                            "relationship_type": conflict_type,
                            "last_interaction_at": now,
                        },
                    )
                )
                await self.session.execute(upsert)
            else:
                existing_strength, existing_notes = existing_pair
                new_strength = min(100, existing_strength + _RELATION_BOOST)
                new_type = self._tier_for_strength(new_strength)
                stmt = (
                    update(Relation)
                    .where(Relation.character_id == src, Relation.target_id == dst)
                    .values(
                        strength=new_strength,
                        relationship_type=new_type,
                        last_interaction_at=now,
                    )
                )
                await self.session.execute(stmt)
            if redis is not None:
                rel_key = RelationGraph.RELATION_KEY.format(character_id=src, target_id=dst)
                mapping = {
                    "relationship_type": new_type,
                    "strength": str(new_strength),
                    "notes": existing_notes,
                    "last_interaction_at": now.isoformat(),
                }
                if defer_redis:
                    self._pending_redis_updates.append((rel_key, mapping, RelationGraph.RELATION_CACHE_TTL_SECONDS))
                else:
                    await redis.hset(rel_key, mapping=mapping)
                    await redis.expire(rel_key, RelationGraph.RELATION_CACHE_TTL_SECONDS)

    @staticmethod
    def _pair_boost_key(src: UUID, dst: UUID, day: str) -> str:
        return f"groupact:rel:{src}:{dst}:{day}"

    @staticmethod
    async def _check_pair_boost_occupied(redis: Any, keys: list[str]) -> list[bool]:
        """只读批量检查当日配额是否已被占用（N RTT -> 1 RTT）。"""
        if not keys:
            return []
        if hasattr(redis, "pipeline"):
            try:
                pipe = redis.pipeline(transaction=False)
                for k in keys:
                    pipe.exists(k)
                flags = await pipe.execute()
                return [bool(f) for f in flags]
            except Exception as exc:
                logger.debug("group_activity_boost_pipeline_fallback", error=str(exc))
        if hasattr(redis, "exists"):
            return [bool(await redis.exists(k)) for k in keys]
        if hasattr(redis, "get"):
            return [(await redis.get(k)) is not None for k in keys]
        return [False for _ in keys]

    @staticmethod
    def _tier_for_strength(strength: int) -> str:
        for threshold, rel_type in RelationGraph.UPGRADE_THRESHOLDS:
            if strength >= threshold:
                return rel_type
        return "stranger"

    @staticmethod
    async def _acquire_pair_boost_budget(redis: Any, src: UUID, dst: UUID) -> bool:
        """尝试占用该方向今日的加成名额；当日已加固过则返回 False"""
        day = datetime.now(UTC).strftime("%Y%m%d")
        key = GroupActivityService._pair_boost_key(src, dst, day)
        acquired = await redis.set(key, "1", nx=True, ex=_PAIR_BOOST_TTL_SECONDS)
        return bool(acquired)


def parse_group_narrative(raw: str) -> str | None:
    """解析 LLM 集体叙事输出；失败返回 None（调用方使用模板回退）"""
    text = raw.strip()
    if text.startswith("```"):
        text = "\n".join(ln for ln in text.split("\n") if not ln.startswith("```")).strip()
    start, end = text.find("{"), text.rfind("}") + 1
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start:end])
    except json.JSONDecodeError:
        return None
    narrative = parsed.get("narrative") if isinstance(parsed, dict) else None
    return narrative.strip() if isinstance(narrative, str) and narrative.strip() else None
