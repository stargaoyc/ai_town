"""双时态语义事实账本与 SQL-native 关系图检索服务（Relational GraphRAG）。

无需引入 Apache AGE / Neo4j 等重型图中间件，复用现有 PostgreSQL 18 关系表提供：
1. `upsert_fact`：按 (character_id, subject, predicate) 自动取代过时旧事实并留痕；
2. `list_active_facts`：按主语/近期生效时间返回当前有效世界与邻里事实；
3. `build_graph_context`：围绕当前在场邻里执行 1-2 跳关系邻域扩展 + 有效事实聚合，
   为 System 2 决策注入紧凑、无过时冲突的关系图上下文。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.db.models import Character, CharacterFact, Relation
from src.memory.admission import TrustLevel, admit_memory_text

logger = get_logger(__name__)

# 可信分级优先级（防止低可信谣言/二手听闻覆写高可信自观察或系统权威事实）
_TRUST_RANK: dict[str, int] = {
    TrustLevel.SYSTEM_VERIFIED.value: 4,
    TrustLevel.USER_CONFIRMED.value: 3,
    TrustLevel.AGENT_OBSERVED.value: 2,
    TrustLevel.USER_CLAIMED.value: 1,
    TrustLevel.USER_TENTATIVE.value: 1,
    TrustLevel.GOSSIP_HEARSAY.value: 0,
}

PROCEDURAL_HABIT_PREDICATE = "生活习惯"
# 程序性记忆治理上限：每角色最多保留最新 N 条活跃「习得习惯」，防止长期运行自我强化膨胀并挤占语义事实窗口
MAX_ACTIVE_PROCEDURAL_HABITS = 5


class CharacterFactService:
    """角色双时态语义事实、程序性习惯与轻量关系图上下文服务。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def upsert_fact(
        self,
        character_id: UUID,
        *,
        subject: str,
        predicate: str,
        content: str,
        trust_level: str = TrustLevel.AGENT_OBSERVED.value,
        source_character_id: UUID | None = None,
        valid_from: datetime | None = None,
    ) -> CharacterFact | None:
        """写入一条新语义/习惯事实；同 (subject, predicate) 仅允许同级或更高可信来源取代旧事实。"""
        clean_subject = " ".join((subject or "").split()).strip()[:80]
        clean_pred = " ".join((predicate or "").split()).strip()[:60]
        if not clean_subject or not clean_pred:
            return None

        admitted, cleaned_content, _reason = admit_memory_text(content, trust_level=trust_level)
        if not admitted or not cleaned_content:
            return None

        now = valid_from or datetime.now(UTC)

        # 检查当前最新有效事实：幂等去重 + 可信优先级防低可信覆写高可信
        existing_stmt = (
            select(CharacterFact)
            .where(
                CharacterFact.character_id == character_id,
                CharacterFact.subject == clean_subject,
                CharacterFact.predicate == clean_pred,
                CharacterFact.invalidated_at.is_(None),
            )
            .order_by(CharacterFact.valid_from.desc())
        )
        active_rows = list((await self.session.execute(existing_stmt)).scalars())
        if active_rows:
            current = active_rows[0]
            if current.content == cleaned_content:
                return current
            existing_rank = _TRUST_RANK.get(str(current.trust_level), 1)
            incoming_rank = _TRUST_RANK.get(str(trust_level), 1)
            if incoming_rank < existing_rank:
                logger.info(
                    "character_fact_lower_trust_rejected",
                    character_id=str(character_id),
                    subject=clean_subject,
                    predicate=clean_pred,
                    existing_trust=current.trust_level,
                    incoming_trust=trust_level,
                )
                return current

        new_fact = CharacterFact(
            character_id=character_id,
            subject=clean_subject,
            predicate=clean_pred,
            content=cleaned_content,
            trust_level=trust_level,
            source_character_id=source_character_id,
            valid_from=now,
        )
        self.session.add(new_fact)
        await self.session.flush()

        if active_rows:
            stale_ids = [r.id for r in active_rows]
            await self.session.execute(
                update(CharacterFact)
                .where(CharacterFact.id.in_(stale_ids))
                .values(invalidated_at=now, superseded_by=new_fact.id)
            )
            logger.info(
                "character_fact_superseded",
                character_id=str(character_id),
                subject=clean_subject,
                predicate=clean_pred,
                superseded_count=len(stale_ids),
            )

        if clean_pred == PROCEDURAL_HABIT_PREDICATE:
            await self._prune_excess_procedural_habits(character_id, now=now)

        return new_fact

    async def _prune_excess_procedural_habits(
        self,
        character_id: UUID,
        *,
        now: datetime,
        max_active: int = MAX_ACTIVE_PROCEDURAL_HABITS,
    ) -> int:
        """淘汰超出容量上限的旧程序性习惯（双时态软失效，保留可审计历史）。"""
        stmt = (
            select(CharacterFact)
            .where(
                CharacterFact.character_id == character_id,
                CharacterFact.predicate == PROCEDURAL_HABIT_PREDICATE,
                CharacterFact.invalidated_at.is_(None),
            )
            .order_by(CharacterFact.valid_from.desc())
        )
        active_habits = list((await self.session.execute(stmt)).scalars())
        if len(active_habits) <= max_active:
            return 0
        overflow_ids = [h.id for h in active_habits[max_active:] if getattr(h, "id", None) is not None]
        if not overflow_ids:
            return 0
        await self.session.execute(
            update(CharacterFact).where(CharacterFact.id.in_(overflow_ids)).values(invalidated_at=now)
        )
        logger.info(
            "procedural_habits_pruned",
            character_id=str(character_id),
            pruned_count=len(overflow_ids),
            max_active=max_active,
        )
        return len(overflow_ids)

    async def list_active_facts(
        self,
        character_id: UUID,
        *,
        subjects: list[str] | None = None,
        limit: int = 12,
    ) -> list[CharacterFact]:
        """查询当前有效语义事实（可选按主语列表过滤）。"""
        stmt = (
            select(CharacterFact)
            .where(
                CharacterFact.character_id == character_id,
                CharacterFact.invalidated_at.is_(None),
            )
            .order_by(CharacterFact.valid_from.desc())
            .limit(max(1, min(limit, 50)))
        )
        if subjects:
            cleaned = [s.strip() for s in subjects if s and s.strip()]
            if cleaned:
                stmt = stmt.where(CharacterFact.subject.in_(cleaned))
        return list((await self.session.execute(stmt)).scalars())

    async def build_graph_context(
        self,
        character_id: UUID,
        *,
        focus_names: list[str] | None = None,
        focus_ids: list[UUID] | None = None,
        limit: int = 6,
    ) -> list[str]:
        """SQL-native 轻量 GraphRAG：融合双时态有效事实、归属标注、程序性习惯与 2-hop 共同熟人桥梁。"""
        lines: list[str] = []

        # 1. 优先命中当前在场对象/关注主语的有效事实，不足再用近期全局有效事实补齐；
        #    对程序性习惯实施槽位配额（最多占一半预算），防止连续多晚沉淀习惯挤空语义事实
        facts = await self.list_active_facts(character_id, subjects=focus_names, limit=limit * 2)
        if len(facts) < limit * 2 and focus_names:
            seen_ids = {f.id for f in facts}
            more = await self.list_active_facts(character_id, limit=limit * 2)
            facts.extend(f for f in more if f.id not in seen_ids)

        slot_budget = max(limit - 2, 2)
        habit_cap = max(1, slot_budget // 2)
        semantic_facts = [f for f in facts if f.predicate != PROCEDURAL_HABIT_PREDICATE]
        habit_facts = [f for f in facts if f.predicate == PROCEDURAL_HABIT_PREDICATE]
        picked_habits = habit_facts[:habit_cap]
        picked_semantic = semantic_facts[: max(0, slot_budget - len(picked_habits))]
        if len(picked_semantic) + len(picked_habits) < slot_budget:
            remaining = slot_budget - len(picked_semantic) - len(picked_habits)
            picked_habits.extend(habit_facts[len(picked_habits) : len(picked_habits) + remaining])
        selected_facts = picked_semantic + picked_habits
        source_ids = {
            f.source_character_id
            for f in selected_facts
            if getattr(f, "source_character_id", None) is not None and f.source_character_id != character_id
        }
        source_name_map: dict[Any, str] = {}
        if source_ids:
            try:
                src_rows = (
                    await self.session.execute(select(Character.id, Character.name).where(Character.id.in_(source_ids)))
                ).all()
                source_name_map = {r[0]: str(r[1]) for r in src_rows}
            except Exception:
                source_name_map = {}

        for fact in selected_facts:
            if fact.predicate == PROCEDURAL_HABIT_PREDICATE:
                lines.append(f"- [习得习惯] {fact.content}")
                continue
            tag = "<hearsay>" if fact.trust_level == TrustLevel.GOSSIP_HEARSAY.value else ""
            end_tag = "</hearsay>" if tag else ""
            src_id = getattr(fact, "source_character_id", None)
            src_name = source_name_map.get(src_id) if src_id is not None else None
            attr_suffix = f"（来源：{src_name}）" if src_name else ""
            lines.append(f"- [已知事实·{fact.subject}] {tag}{fact.content}{end_tag}{attr_suffix}")

        # 2. 2-hop 共同熟人桥梁（仅在同场景有陌生/浅交邻里时发现“朋友的朋友”线索）
        if focus_ids:
            my_friends_rows = (
                await self.session.execute(
                    select(Relation.target_id)
                    .where(Relation.character_id == character_id, Relation.strength >= 45)
                    .limit(12)
                )
            ).all()
            my_friend_ids = [r[0] for r in my_friends_rows]
            if my_friend_ids:
                bridge_rows = (
                    await self.session.execute(
                        select(Relation.character_id, Relation.target_id, Relation.relationship_type)
                        .where(
                            Relation.character_id.in_(my_friend_ids),
                            Relation.target_id.in_(focus_ids),
                            Relation.strength >= 45,
                        )
                        .limit(3)
                    )
                ).all()
                if bridge_rows:
                    lookup_ids = {r[0] for r in bridge_rows} | {r[1] for r in bridge_rows}
                    name_rows = (
                        await self.session.execute(
                            select(Character.id, Character.name).where(Character.id.in_(lookup_ids))
                        )
                    ).all()
                    name_map: dict[Any, str] = {r[0]: str(r[1]) for r in name_rows}
                    for mid_id, tgt_id, rel_type in bridge_rows:
                        mid_name = name_map.get(mid_id)
                        tgt_name = name_map.get(tgt_id)
                        if mid_name and tgt_name:
                            lines.append(f"- [人脉关联] 你的熟人「{mid_name}」与「{tgt_name}」关系不错（{rel_type}）")

        return lines[:limit]
