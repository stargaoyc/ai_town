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


class CharacterFactService:
    """角色双时态语义事实与轻量关系图上下文服务。"""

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
        valid_from: datetime | None = None,
    ) -> CharacterFact | None:
        """写入一条新语义事实，并自动使同 (subject, predicate) 的旧有效事实失效。"""
        clean_subject = " ".join((subject or "").split()).strip()[:80]
        clean_pred = " ".join((predicate or "").split()).strip()[:60]
        if not clean_subject or not clean_pred:
            return None

        admitted, cleaned_content, _reason = admit_memory_text(content, trust_level=trust_level)
        if not admitted or not cleaned_content:
            return None

        now = valid_from or datetime.now(UTC)

        # 检查是否与当前最新有效事实完全一致（幂等去重）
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
        if active_rows and active_rows[0].content == cleaned_content:
            return active_rows[0]

        new_fact = CharacterFact(
            character_id=character_id,
            subject=clean_subject,
            predicate=clean_pred,
            content=cleaned_content,
            trust_level=trust_level,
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

        return new_fact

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
        """SQL-native 轻量 GraphRAG：融合双时态有效事实 + 1-2 跳共同熟人桥梁。"""
        lines: list[str] = []

        # 1. 优先命中当前在场对象/关注主语的有效事实，不足再用近期全局有效事实补齐
        facts = await self.list_active_facts(character_id, subjects=focus_names, limit=limit)
        if len(facts) < limit and focus_names:
            seen_ids = {f.id for f in facts}
            more = await self.list_active_facts(character_id, limit=limit)
            facts.extend(f for f in more if f.id not in seen_ids)
        for fact in facts[: max(limit - 2, 2)]:
            tag = "<hearsay>" if fact.trust_level == TrustLevel.GOSSIP_HEARSAY.value else ""
            end_tag = "</hearsay>" if tag else ""
            lines.append(f"- [已知事实·{fact.subject}] {tag}{fact.content}{end_tag}")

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
