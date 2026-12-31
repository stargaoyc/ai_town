"""每日计划生成服务：按世界日幂等生成活跃角色的当日计划。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from structlog import get_logger

from src.db.repositories import CharacterRepository, PlanRepository
from src.llm.prompts import PromptTemplates

logger = get_logger(__name__)

_DAILY_PLAN_MAX_PER_CHARACTER = 2
# 批量生成当日计划时的有界并发度，避免多角色串行超窗且不冲击数据库连接池
_DAILY_PLAN_CONCURRENCY = 4


class DailyPlanService:
    """每日计划生成：按角色档案 + 世界时间生成当日待办"""

    def __init__(self, session_factory: Any, llm: Any, prompts: PromptTemplates):
        self.session_factory = session_factory
        self.llm = llm
        self.prompts = prompts

    async def generate_for_all_characters(self, world_now: datetime) -> int:
        """为所有活跃角色生成当日计划（幂等，按世界日）

        Args:
            world_now: 当前世界时间（用于幂等键与 prompt 时段描述）

        Returns:
            实际生成计划数
        """
        day_key = world_now.date()
        # 阶段一：短会话筛选需要生成今日计划的活跃角色，避免持 DB 连接等待多轮 LLM 调用
        pending_chars: list[tuple[Any, str, str, str]] = []
        async with self.session_factory() as session:
            chars = await CharacterRepository(session).get_active_characters()
            plan_repo = PlanRepository(session)
            existing_ids: set[Any] | None = None
            if hasattr(plan_repo, "get_character_ids_with_daily_plan_on"):
                existing_ids = await plan_repo.get_character_ids_with_daily_plan_on(day_key)
            for char in chars:
                if existing_ids is not None:
                    if char.id in existing_ids:
                        continue
                elif await plan_repo.has_daily_plan_on(char.id, day_key):
                    continue
                raw_pers = (char.traits or {}).get("personality")
                if isinstance(raw_pers, list):
                    personality = ", ".join(str(p).strip() for p in raw_pers if p and str(p).strip()) or "无"
                elif isinstance(raw_pers, str) and raw_pers.strip():
                    personality = raw_pers.strip()
                else:
                    personality = "无"
                pending_chars.append((char.id, char.name, personality, char.backstory or "无"))

        # 阶段二：有界并发调用 LLM 生成计划，成功后逐角色短会话落库
        sem = asyncio.Semaphore(_DAILY_PLAN_CONCURRENCY)

        async def _generate_one(char_id: Any, char_name: str, personality: str, backstory: str) -> int:
            async with sem:
                plans = await self._request_daily_plans(
                    char_id=char_id,
                    char_name=char_name,
                    personality=personality,
                    backstory=backstory,
                    world_now=world_now,
                )
            if not plans:
                return 0
            try:
                async with self.session_factory() as session:
                    plan_repo = PlanRepository(session)
                    count_for_char = 0
                    for item in plans:
                        if hasattr(session, "begin_nested"):
                            try:
                                async with session.begin_nested():
                                    await plan_repo.create_plan(
                                        char_id,
                                        title=item["title"],
                                        description=item["description"],
                                        reason=item["reason"],
                                        type="daily",
                                        priority=3,
                                        plan_date=day_key,
                                    )
                                    count_for_char += 1
                            except IntegrityError:
                                logger.info(
                                    "daily_plan_concurrent_duplicate_skipped",
                                    character_id=str(char_id),
                                    title=item["title"],
                                    day=str(day_key),
                                )
                        else:
                            await plan_repo.create_plan(
                                char_id,
                                title=item["title"],
                                description=item["description"],
                                reason=item["reason"],
                                type="daily",
                                priority=3,
                                plan_date=day_key,
                            )
                            count_for_char += 1
                    if count_for_char:
                        logger.info(
                            "daily_plan_created",
                            character_id=str(char_id),
                            count=count_for_char,
                            day=str(day_key),
                        )
                    return count_for_char
            except IntegrityError:
                logger.info(
                    "daily_plan_concurrent_duplicate_skipped",
                    character_id=str(char_id),
                    day=str(day_key),
                )
                return 0

        counts = await asyncio.gather(
            *(
                _generate_one(char_id, char_name, personality, backstory)
                for char_id, char_name, personality, backstory in pending_chars
            )
        )
        created = sum(counts)
        if created:
            logger.info("daily_plans_generated", day=str(day_key), count=created)
        return created

    async def _request_daily_plans(
        self,
        *,
        char_id: Any,
        char_name: str,
        personality: str,
        backstory: str,
        world_now: datetime,
    ) -> list[dict[str, Any]]:
        """在事务外调用 LLM 生成单角色的当日计划条目列表。"""
        prompt = self.prompts.render(
            "daily_plan",
            character_name=char_name,
            personality=personality,
            backstory=backstory,
            world_time=world_now.isoformat(),
        )
        schema = {
            "type": "object",
            "properties": {
                "plans": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                        "required": ["title"],
                    },
                }
            },
        }
        try:
            try:
                result = await self.llm.structured_output(prompt, schema, model="utility")
            except TypeError:
                result = await self.llm.structured_output(prompt, schema)
        except Exception as e:
            logger.warning("daily_plan_llm_failed", character_id=str(char_id), error=str(e))
            return []

        items: list[dict[str, Any]] = []
        seen_titles: set[str] = set()
        raw_plans = result.get("plans") if isinstance(result, dict) else None
        for item in raw_plans if isinstance(raw_plans, list) else []:
            if len(items) >= _DAILY_PLAN_MAX_PER_CHARACTER:
                break
            if not isinstance(item, dict):
                continue
            title = item.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            clean_title = title.strip()[:180]
            if clean_title in seen_titles:
                continue
            seen_titles.add(clean_title)
            description = item.get("description")
            reason = item.get("reason")
            items.append(
                {
                    "title": clean_title,
                    "description": description.strip()[:1000] if isinstance(description, str) else None,
                    "reason": reason.strip()[:2000] if isinstance(reason, str) and reason.strip() else None,
                }
            )
        return items
