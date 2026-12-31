"""角色关系图谱

管理角色间的关系，包括首次互动初始化、关系更新、关系查询。
基于有向图模型：A→B 和 B→A 是两条独立记录。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models.relation import Relation
from src.db.repositories.relation_repo import RelationRepository
from src.db.session import register_post_commit

logger = structlog.get_logger(__name__)


@dataclass
class RelationSnapshot:
    """关系快照（单向：character 对 target 的认知）"""

    character_id: UUID
    target_id: UUID
    relationship_type: str
    strength: int  # 关系强度 0-100
    last_interaction_at: datetime | None
    notes: str | None


class RelationGraph:
    """角色关系图谱

    用法：
        graph = RelationGraph(session, redis)
        # 首次互动初始化（双向）
        await graph.ensure_relation(char_a, char_b)
        # 互动后更新（双向同步）
        await graph.update_on_interaction(char_a, char_b, strength_delta=+5)
        # 查询 A 对 B 的关系
        snapshot = await graph.get_relation(char_a, char_b)

    职责：
    1. 首次互动时创建双向关系记录（默认 stranger）
    2. 互动后更新关系强度，自动升级关系类型
    3. Redis 缓存关系快照，PG 持久化
    """

    RELATION_KEY = "rel:{character_id}:{target_id}"
    RELATION_CACHE_TTL_SECONDS = 3600

    # 关系升级阈值（基于 strength）
    UPGRADE_THRESHOLDS: list[tuple[int, str]] = [
        (90, "best_friend"),
        (70, "close_friend"),
        (40, "friend"),
        (20, "acquaintance"),
        (0, "stranger"),
    ]

    def __init__(self, session: AsyncSession, redis: Redis, *, defer_cache: bool = False):
        self.session = session
        self.redis = redis
        self.repo = RelationRepository(session)
        self.defer_cache = defer_cache
        self._pending_cache_relations: list[Relation] = []

    async def flush_cache(self) -> int:
        """在调用方 PG 事务 commit 成功后按边去重并批量 pipeline 刷新暂存的 Redis 关系缓存，杜绝回滚脏缓存。"""
        if not self._pending_cache_relations:
            return 0
        deduped: dict[tuple[UUID, UUID], Relation] = {}
        for rel in self._pending_cache_relations:
            deduped[(rel.character_id, rel.target_id)] = rel
        self._pending_cache_relations.clear()
        snapshots = [self._to_snapshot(rel) for rel in deduped.values()]
        if hasattr(self.redis, "pipeline"):
            pipe = self.redis.pipeline(transaction=False)
            for snap in snapshots:
                key = self.RELATION_KEY.format(character_id=snap.character_id, target_id=snap.target_id)
                pipe.hset(
                    key,
                    mapping={
                        "relationship_type": snap.relationship_type,
                        "strength": str(snap.strength),
                        "notes": snap.notes or "",
                        "last_interaction_at": snap.last_interaction_at.isoformat() if snap.last_interaction_at else "",
                    },
                )
                pipe.expire(key, self.RELATION_CACHE_TTL_SECONDS)
            await pipe.execute()
        else:
            for snap in snapshots:
                await self._cache_snapshot(snap)
        return len(snapshots)

    def _enqueue_or_cache(self, relation: Relation) -> bool:
        """defer_cache=True 时人工暂存；否则若会话支持 post_commit 钩子则自动延后至 PG 提交后刷新。"""
        if self.defer_cache:
            self._pending_cache_relations.append(relation)
            return True
        snapshot = self._to_snapshot(relation)

        async def _write_after_commit() -> None:
            await self._cache_snapshot(snapshot)

        return register_post_commit(self.session, _write_after_commit)

    async def ensure_relation(self, char_a: UUID, char_b: UUID, *, _cache: bool = True) -> tuple[Relation, Relation]:
        """确保两个角色间存在双向关系记录

        如果不存在则创建默认关系（stranger, strength=20）。

        Args:
            char_a: 角色 A ID
            char_b: 角色 B ID

        Returns:
            (A→B 关系, B→A 关系)
        """
        # 创建双向关系
        rel_ab = await self.repo.get_or_create(char_a, char_b)
        rel_ba = await self.repo.get_or_create(char_b, char_a)

        # 缓存到 Redis（update_on_interaction 内部调用时传入 _cache=False，避免先写旧值再写新值）
        if _cache:
            if not self._enqueue_or_cache(rel_ab):
                await self._cache_relation(rel_ab)
            if not self._enqueue_or_cache(rel_ba):
                await self._cache_relation(rel_ba)

        logger.debug("relation_ensured", char_a=str(char_a), char_b=str(char_b))
        return rel_ab, rel_ba

    async def update_on_interaction(
        self,
        char_a: UUID,
        char_b: UUID,
        strength_delta: int = 0,
        notes: str | None = None,
        *,
        delta_ab: int | None = None,
        delta_ba: int | None = None,
        notes_ab: str | None = None,
        notes_ba: str | None = None,
    ) -> tuple[RelationSnapshot, RelationSnapshot]:
        """互动后更新双向关系（支持对称默认与非对称方向覆盖）。

        Args:
            char_a: 角色 A
            char_b: 角色 B
            strength_delta: 默认双向关系强度变化
            notes: 默认双向认知笔记（仅非 None 时覆写）
            delta_ab: 可选，覆盖 A→B 方向的关系增量（非对称关系演化）
            delta_ba: 可选，覆盖 B→A 方向的关系增量
            notes_ab: 可选，覆盖 A→B 方向的印象笔记
            notes_ba: 可选，覆盖 B→A 方向的印象笔记

        Returns:
            (A→B 快照, B→A 快照)
        """
        # 确保关系存在（暂不写缓存，待下方更新完成后一次性写入最终值）
        rel_ab, rel_ba = await self.ensure_relation(char_a, char_b, _cache=False)

        # 先捕获旧类型：repo 更新与缓存覆写都会改写同一对象属性，
        # 若在更新后才取「旧值」再比较，条件恒为 False，升级日志永远不可达
        old_type_ab = rel_ab.relationship_type
        old_type_ba = rel_ba.relationship_type

        eff_delta_ab = strength_delta if delta_ab is None else delta_ab
        eff_delta_ba = strength_delta if delta_ba is None else delta_ba
        eff_notes_ab = notes_ab if notes_ab is not None else notes
        eff_notes_ba = notes_ba if notes_ba is not None else notes

        now = datetime.now(UTC)

        # 更新 A→B（仅在显式提供 notes 时更新，避免普通互动将既有关系笔记清空为 NULL）
        new_strength_ab = self._clamp(rel_ab.strength + eff_delta_ab, 0, 100)
        new_type_ab = self._determine_type(new_strength_ab)
        ab_fields: dict[str, Any] = {
            "strength": new_strength_ab,
            "relationship_type": new_type_ab,
            "last_interaction_at": now,
        }
        if eff_notes_ab is not None:
            ab_fields["notes"] = eff_notes_ab
        await self.repo.update_relation(char_a, char_b, **ab_fields)

        # 更新 B→A
        new_strength_ba = self._clamp(rel_ba.strength + eff_delta_ba, 0, 100)
        new_type_ba = self._determine_type(new_strength_ba)
        ba_fields: dict[str, Any] = {
            "strength": new_strength_ba,
            "relationship_type": new_type_ba,
            "last_interaction_at": now,
        }
        if eff_notes_ba is not None:
            ba_fields["notes"] = eff_notes_ba
        await self.repo.update_relation(char_b, char_a, **ba_fields)

        # 更新 Redis 缓存
        rel_ab.strength = new_strength_ab
        rel_ab.relationship_type = new_type_ab
        rel_ab.last_interaction_at = now
        if eff_notes_ab is not None:
            rel_ab.notes = eff_notes_ab
        rel_ba.strength = new_strength_ba
        rel_ba.relationship_type = new_type_ba
        rel_ba.last_interaction_at = now
        if eff_notes_ba is not None:
            rel_ba.notes = eff_notes_ba
        if not self._enqueue_or_cache(rel_ab):
            await self._cache_relation(rel_ab)
        if not self._enqueue_or_cache(rel_ba):
            await self._cache_relation(rel_ba)

        # 记录关系类型变化（保留「关系升级」前缀兼容既有告警/单测，同时附带结构化字段便于 Loki 检索）
        if new_type_ab != old_type_ab:
            logger.info(
                f"关系升级: {char_a} -> {char_b}: {old_type_ab} -> {new_type_ab}",
                character_id=str(char_a),
                target_id=str(char_b),
                old_type=old_type_ab,
                new_type=new_type_ab,
            )
        if new_type_ba != old_type_ba:
            logger.info(
                f"关系升级: {char_b} -> {char_a}: {old_type_ba} -> {new_type_ba}",
                character_id=str(char_b),
                target_id=str(char_a),
                old_type=old_type_ba,
                new_type=new_type_ba,
            )

        return (
            self._to_snapshot(rel_ab),
            self._to_snapshot(rel_ba),
        )

    async def get_relation(self, character_id: UUID, target_id: UUID) -> RelationSnapshot | None:
        """查询单向关系快照（优先读取 Redis 缓存，Redis 异常或未命中时回源 PG）。"""
        key = self.RELATION_KEY.format(character_id=character_id, target_id=target_id)
        cached: dict[Any, Any] | None = None
        try:
            cached = await self.redis.hgetall(key)
        except Exception as exc:
            logger.debug("relation_cache_read_fallback_pg", key=key, error=str(exc))
        if cached:
            decoded: dict[str, str] = {
                (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
                    v.decode("utf-8") if isinstance(v, bytes | bytearray) else str(v)
                )
                for k, v in cached.items()
            }
            notes_raw = decoded.get("notes")
            last_raw = decoded.get("last_interaction_at")
            last_dt: datetime | None = None
            if last_raw:
                try:
                    last_dt = datetime.fromisoformat(last_raw.strip().strip('"'))
                except ValueError:
                    last_dt = None
            try:
                strength_val = int(decoded.get("strength", "20").strip().strip('"'))
            except (TypeError, ValueError):
                strength_val = 20
            rel_type = decoded.get("relationship_type", "stranger").strip().strip('"') or "stranger"
            return RelationSnapshot(
                character_id=character_id,
                target_id=target_id,
                relationship_type=rel_type,
                strength=self._clamp(strength_val, 0, 100),
                last_interaction_at=last_dt,
                notes=notes_raw if notes_raw else None,
            )

        # 纯只读回源 PG：不存在关系时返回 None，不在读路径中隐式 INSERT 幽灵关系行
        if hasattr(self.repo, "get_relation"):
            rel = await self.repo.get_relation(character_id, target_id)
            if rel is None:
                return None
        else:
            rel = await self.repo.get_or_create(character_id, target_id)
        try:
            await self._cache_relation(rel)
        except Exception as exc:
            logger.debug("relation_cache_backfill_failed", key=key, error=str(exc))
        return self._to_snapshot(rel)

    async def get_all_relations(self, character_id: UUID) -> list[RelationSnapshot]:
        """获取角色的所有出向关系"""
        relations = await self.repo.get_relations(character_id)
        return [self._to_snapshot(r) for r in relations]

    def _determine_type(self, strength: int) -> str:
        """根据强度判定关系类型"""
        for threshold, rel_type in self.UPGRADE_THRESHOLDS:
            if strength >= threshold:
                return rel_type
        return "stranger"

    async def _cache_snapshot(self, snapshot: RelationSnapshot) -> None:
        """写入不可变关系快照至 Redis 并设置 TTL（单次 pipeline 合并 HSET+EXPIRE，2 RTT -> 1 RTT）。"""
        key = self.RELATION_KEY.format(
            character_id=snapshot.character_id,
            target_id=snapshot.target_id,
        )
        mapping = {
            "relationship_type": snapshot.relationship_type,
            "strength": str(snapshot.strength),
            "notes": snapshot.notes or "",
            "last_interaction_at": snapshot.last_interaction_at.isoformat() if snapshot.last_interaction_at else "",
        }
        if hasattr(self.redis, "pipeline"):
            pipe = self.redis.pipeline(transaction=False)
            pipe.hset(key, mapping=mapping)  # type: ignore[arg-type]
            pipe.expire(key, self.RELATION_CACHE_TTL_SECONDS)
            await pipe.execute()
            return
        await self.redis.hset(key, mapping=mapping)  # type: ignore[arg-type]
        await self.redis.expire(key, self.RELATION_CACHE_TTL_SECONDS)

    async def _cache_relation(self, relation: Relation) -> None:
        """缓存关系快照到 Redis 并设置 TTL，防止冷门关系永久占用内存。"""
        await self._cache_snapshot(self._to_snapshot(relation))

    @staticmethod
    def _to_snapshot(relation: Relation) -> RelationSnapshot:
        """模型转快照"""
        return RelationSnapshot(
            character_id=relation.character_id,
            target_id=relation.target_id,
            relationship_type=relation.relationship_type,
            strength=relation.strength,
            last_interaction_at=relation.last_interaction_at,
            notes=relation.notes,
        )

    @staticmethod
    def _clamp(value: int, min_val: int, max_val: int) -> int:
        """限制值范围"""
        return max(min_val, min(max_val, value))
