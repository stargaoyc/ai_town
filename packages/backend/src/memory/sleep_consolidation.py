"""睡时认知整合服务（Sleep-Time Cognitive Consolidation）。

借鉴 Letta Sleep-Time Compute 理念：利用角色虚拟夜间睡眠窗口，在后台以低价 utility 模型
对当日碎片记忆进行预整合，将高频互动对象沉淀为简洁的关系印象笔记（Relation.notes），
并生成一条高密度的日终认知摘要记忆，提升次日对话与 System 2 决策的一致性。
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from structlog import get_logger

from src.config import settings
from src.db.repositories import CharacterRepository, MemoryRepository
from src.memory.admission import TrustLevel
from src.memory.episode_service import EpisodeService
from src.modules.relation.graph import RelationGraph

logger = get_logger(__name__)

_SLEEP_CONSOLIDATION_KEY = "sleep:consolidated:{character_id}:{world_date}"
_SLEEP_KEY_TTL_SECONDS = 48 * 3600


def _strip_json(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    if text.startswith("```"):
        text = "\n".join(ln for ln in text.splitlines() if not ln.startswith("```")).strip()
    start, end = text.find("{"), text.rfind("}") + 1
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start:end])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


class SleepConsolidationService:
    """角色夜间睡时认知整合器（每角色每虚拟日最多执行 1 次）。"""

    def __init__(
        self,
        *,
        session_factory: Any,
        redis: Any | None,
        llm: Any,
        prompts: Any | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.redis = redis
        self.llm = llm
        self.prompts = prompts

    async def _has_daily_slot(self, character_id: UUID, world_date: str) -> bool:
        """O(1) 快速检查当日是否已完成整合，避免睡眠窗口内反复查询数据库。"""
        if self.redis is None or not hasattr(self.redis, "exists"):
            return False
        key = _SLEEP_CONSOLIDATION_KEY.format(character_id=character_id, world_date=world_date)
        return bool(await self.redis.exists(key))

    async def _claim_daily_slot(self, character_id: UUID, world_date: str) -> bool:
        if self.redis is None:
            return True
        key = _SLEEP_CONSOLIDATION_KEY.format(character_id=character_id, world_date=world_date)
        acquired = await self.redis.set(key, "1", ex=_SLEEP_KEY_TTL_SECONDS, nx=True)
        return bool(acquired)

    async def _release_daily_slot(self, character_id: UUID, world_date: str) -> None:
        """在 LLM 失败或解析异常时释放当日幂等槽，允许同一睡眠窗后续重试。"""
        if self.redis is None:
            return
        key = _SLEEP_CONSOLIDATION_KEY.format(character_id=character_id, world_date=world_date)
        try:
            await self.redis.delete(key)
        except Exception as exc:
            logger.debug("sleep_consolidation_release_slot_failed", character_id=str(character_id), error=str(exc))

    def _render_prompt(self, character_name: str, top_partner_name: str, snippets: list[str]) -> str:
        """优先经 PromptTemplates 渲染 configs/prompts/sleep_consolidation.yaml，缺省回退精简格式。"""
        from src.runtime import get_prompts

        partner_instruction = (
            f"，并顺便用一句话（不超过 35 字）更新你对今天交流最多的「{top_partner_name}」的印象笔记。"
            if top_partner_name
            else "。"
        )
        snippets_text = "\n".join(snippets)
        prompts = self.prompts or get_prompts()
        if prompts is not None:
            try:
                return str(
                    prompts.render(
                        "sleep_consolidation",
                        character_name=character_name,
                        partner_instruction=partner_instruction,
                        snippets_text=snippets_text,
                    )
                )
            except Exception as exc:
                logger.warning("sleep_consolidation_prompt_render_failed", error=str(exc))
        return (
            f"你是角色「{character_name}」的夜间记忆整合模块。"
            "请将今天发生的经历提炼成一条精炼的日终认知备忘（不超过 100 字）"
            f"{partner_instruction}\n今日经历：\n{snippets_text}\n"
            '请仅输出严格 JSON：{"digest": "<日终认知备忘>", '
            '"partner_note": "<对主要互动对象的一句话印象，无则为空字符串>"}'
        )

    async def consolidate_character(
        self,
        character_id: UUID,
        character_name: str,
        *,
        world_now: datetime,
        window_hours: int = 24,
        window_seconds: float | None = None,
    ) -> dict[str, Any]:
        """对单个处于睡眠时段的角色执行日终记忆整合与关系印象刷新。"""
        # 逻辑睡眠日（减 12h 归属同一夜班日）：确保 early_bird(22-6)/normal(23-7)/night_owl(2-10)
        # 跨过午夜 00:00 时仍共享同一幂等槽，彻底杜绝同一晚重复整合两次
        world_date = (world_now - timedelta(hours=12)).date().isoformat()
        if await self._has_daily_slot(character_id, world_date):
            return {"consolidated": False, "reason": "already_consolidated"}

        effective_seconds = window_seconds if window_seconds is not None else float(window_hours) * 3600.0
        now_utc = datetime.now(UTC)
        since = now_utc - timedelta(seconds=max(effective_seconds, 60.0))
        async with self.session_factory() as session:
            mem_repo = MemoryRepository(session)
            try:
                episodes = await mem_repo.get_by_character_and_time_range(
                    character_id,
                    start_date=since,
                    end_date=now_utc,
                    limit=40,
                    newest_first=True,
                )
            except TypeError:
                episodes = await mem_repo.get_by_character_and_time_range(
                    character_id,
                    start_date=since,
                    end_date=now_utc,
                    limit=40,
                )

        if len(episodes) < 3:
            return {"consolidated": False, "reason": "insufficient_episodes"}

        if not await self._claim_daily_slot(character_id, world_date):
            return {"consolidated": False, "reason": "already_consolidated"}

        # MemoryRepository.get_by_character_and_time_range(..., newest_first=True) 截取最新 limit 条后
        # 已翻回时间正序（index -1 最新）；若外部替身返回带时间戳的倒序列表则先归一为正序，再取末尾最新 15 条
        ordered_episodes = list(episodes)
        if (
            len(ordered_episodes) >= 2
            and getattr(ordered_episodes[0], "timestamp", None) is not None
            and getattr(ordered_episodes[-1], "timestamp", None) is not None
            and ordered_episodes[0].timestamp > ordered_episodes[-1].timestamp
        ):
            ordered_episodes.reverse()
        recent_episodes = ordered_episodes[-15:]
        snippets = [f"- {ep.content[:120]}" for ep in recent_episodes]
        partner_counts: Counter[UUID] = Counter()
        for ep in episodes:
            for rel_id in ep.related_characters or []:
                if rel_id != character_id:
                    partner_counts[rel_id] += 1

        top_partner_id: UUID | None = partner_counts.most_common(1)[0][0] if partner_counts else None
        top_partner_name = ""
        if top_partner_id is not None:
            async with self.session_factory() as session:
                partner = await CharacterRepository(session).get_by_id(top_partner_id)
                if partner is not None:
                    top_partner_name = partner.name

        prompt = self._render_prompt(character_name, top_partner_name, snippets)

        try:
            try:
                raw = await self.llm.chat(prompt, model="utility")
            except TypeError:
                raw = await self.llm.chat(prompt)
        except Exception as exc:
            await self._release_daily_slot(character_id, world_date)
            logger.warning("sleep_consolidation_llm_failed", character_id=str(character_id), error=str(exc))
            return {"consolidated": False, "reason": "llm_failed"}

        parsed = _strip_json(raw)
        if not parsed:
            await self._release_daily_slot(character_id, world_date)
            return {"consolidated": False, "reason": "parse_failed"}

        digest = str(parsed.get("digest") or "").strip()[:240]
        partner_note = str(parsed.get("partner_note") or "").strip()[:120]
        habit_rule = str(parsed.get("habit_rule") or "").strip()[:80]
        if not digest:
            await self._release_daily_slot(character_id, world_date)
            return {"consolidated": False, "reason": "empty_digest"}

        deferred_graph: Any = None
        try:
            async with self.session_factory() as session:
                ep_svc = EpisodeService(self.llm, MemoryRepository(session), prompts=self.prompts)
                await ep_svc.create_episode(
                    character_id=character_id,
                    content=f"[睡前整理 {world_date}] {digest}",
                    action_id="sleep_consolidation",
                    importance=6,
                    source_type="reflection",
                    trust_level=TrustLevel.AGENT_OBSERVED.value,
                    skip_llm_scoring=True,
                )
                if top_partner_id is not None and partner_note:
                    if self.redis is not None:
                        try:
                            graph = RelationGraph(session, self.redis, defer_cache=True)
                        except TypeError:
                            graph = RelationGraph(session, self.redis)
                        await graph.update_on_interaction(
                            character_id,
                            top_partner_id,
                            delta_ab=0,
                            delta_ba=0,
                            notes_ab=partner_note,
                        )
                        if hasattr(graph, "flush_cache") and getattr(graph, "defer_cache", False):
                            deferred_graph = graph
                    if top_partner_name:
                        try:
                            from src.memory.fact_ledger_service import CharacterFactService

                            if hasattr(session, "begin_nested"):
                                async with session.begin_nested():
                                    await CharacterFactService(session).upsert_fact(
                                        character_id,
                                        subject=top_partner_name,
                                        predicate="关系印象",
                                        content=partner_note,
                                        source_character_id=top_partner_id,
                                    )
                            else:
                                await CharacterFactService(session).upsert_fact(
                                    character_id,
                                    subject=top_partner_name,
                                    predicate="关系印象",
                                    content=partner_note,
                                    source_character_id=top_partner_id,
                                )
                        except Exception as fact_exc:
                            logger.debug("sleep_fact_upsert_skipped", error=str(fact_exc))
                if habit_rule:
                    try:
                        from src.memory.fact_ledger_service import (
                            PROCEDURAL_HABIT_PREDICATE,
                            CharacterFactService,
                        )

                        if hasattr(session, "begin_nested"):
                            async with session.begin_nested():
                                await CharacterFactService(session).upsert_fact(
                                    character_id,
                                    subject=f"{character_name}·{world_date}",
                                    predicate=PROCEDURAL_HABIT_PREDICATE,
                                    content=habit_rule,
                                    trust_level=TrustLevel.AGENT_OBSERVED.value,
                                )
                        else:
                            await CharacterFactService(session).upsert_fact(
                                character_id,
                                subject=f"{character_name}·{world_date}",
                                predicate=PROCEDURAL_HABIT_PREDICATE,
                                content=habit_rule,
                                trust_level=TrustLevel.AGENT_OBSERVED.value,
                            )
                    except Exception as habit_exc:
                        logger.debug("sleep_habit_upsert_skipped", error=str(habit_exc))
        except Exception:
            await self._release_daily_slot(character_id, world_date)
            raise

        if deferred_graph is not None:
            try:
                await deferred_graph.flush_cache()
            except Exception as exc:
                logger.debug("sleep_relation_cache_flush_failed", character_id=str(character_id), error=str(exc))

        logger.info(
            "sleep_consolidation_completed",
            character_id=str(character_id),
            world_date=world_date,
            updated_partner_note=bool(top_partner_id and partner_note),
            learned_habit=bool(habit_rule),
        )
        return {
            "consolidated": True,
            "digest": digest,
            "partner_id": str(top_partner_id) if top_partner_id else None,
            "partner_note": partner_note or None,
            "habit_rule": habit_rule or None,
        }

    async def consolidate_sleeping_characters(
        self,
        *,
        world_now: datetime,
        schedule_system: Any,
        window_seconds: float | None = None,
    ) -> dict[str, int]:
        """批量扫描当前处于虚拟睡眠窗口的活跃角色并执行幂等整合。"""
        if not settings.sleep_consolidation_enabled:
            return {"checked": 0, "consolidated": 0, "skipped": 0}

        async with self.session_factory() as session:
            characters = await CharacterRepository(session).get_active_characters()

        checked = 0
        consolidated = 0
        skipped = 0
        hour = world_now.hour
        for char in characters:
            sched = schedule_system.get_schedule_from_traits(char.traits or {})
            if not schedule_system.is_sleeping(sched, hour):
                continue
            checked += 1
            try:
                res = await self.consolidate_character(
                    char.id,
                    char.name,
                    world_now=world_now,
                    window_seconds=window_seconds,
                )
                if res.get("consolidated"):
                    consolidated += 1
                else:
                    skipped += 1
            except Exception as exc:
                skipped += 1
                logger.warning("sleep_consolidation_char_error", character_id=str(char.id), error=str(exc))

        return {"checked": checked, "consolidated": consolidated, "skipped": skipped}
