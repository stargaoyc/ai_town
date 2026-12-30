"""计划生命周期维护调度模块：当日计划生成、滚动过期与短期计划超期补救。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import and_, func, or_, update
from sqlalchemy.engine import CursorResult
from structlog import get_logger

from src import runtime
from src.config import settings
from src.core.clock import world_time_from_state as _world_time_from_state
from src.db.models import PersonMemoryEntry, Plan
from src.db.session import db, savepoint
from src.memory.daily_plan_service import DailyPlanService

logger = get_logger(__name__)

# 每日计划轮询间隔（真实秒）：需严格小于清晨 06:00-09:00（3 虚拟小时，默认 20x 下为 540s）窗口长度
DAILY_PLAN_POLL_INTERVAL_SECONDS = 240


async def daily_plan_loop() -> None:
    """清晨世界时间窗口（06:00-09:00）幂等生成各活跃角色的当日计划。"""
    interval = DAILY_PLAN_POLL_INTERVAL_SECONDS
    logger.info("daily_plan_loop_started", interval=interval)

    while True:
        try:
            await asyncio.sleep(interval)

            redis = runtime.get_redis()
            if not redis:
                continue
            world_state = await redis.hgetall("world:state")
            world_now = _world_time_from_state(world_state) if world_state else None
            if world_now is None:
                continue

            if not 6 <= world_now.hour < 9:
                continue

            llm = runtime.get_llm()
            prompts = runtime.get_prompts()
            if llm is None or prompts is None:
                continue
            service = DailyPlanService(session_factory=db.session, llm=llm, prompts=prompts)
            try:
                created = await service.generate_for_all_characters(world_now)
                if created:
                    logger.info("daily_plan_loop_batch", day=world_now.strftime("%Y-%m-%d"), created=created)
            except Exception as e:
                logger.error("daily_plan_loop_batch_failed", error=str(e), exc_info=True)
        except asyncio.CancelledError:
            logger.info("daily_plan_loop_cancelled")
            raise
        except Exception as e:
            logger.error("daily_plan_loop_error", error=str(e), exc_info=True)


async def expire_daily_plans(session_factory: Any | None = None, world_now: datetime | None = None) -> int:
    """将已过世界日期的 active daily 计划置为 expired（兼顾无 plan_date 的 LLM 自建当日计划防永久滞留）。"""
    factory = session_factory or db.session
    cutoff = datetime.now(UTC) - timedelta(hours=settings.daily_plan_ttl_hours)
    async with factory() as session:
        stmt = update(Plan).where(Plan.type == "daily", Plan.status == "active")
        if world_now is not None:
            stmt = stmt.where(
                or_(
                    and_(Plan.plan_date.is_not(None), Plan.plan_date < world_now.date()),
                    and_(Plan.plan_date.is_(None), Plan.created_at < cutoff),
                )
            )
        else:
            stmt = stmt.where(Plan.created_at < cutoff)
        stmt = stmt.values(status="expired", updated_at=func.now())
        result = cast("CursorResult[Any]", await session.execute(stmt))
        count = int(result.rowcount or 0)
        if count:
            logger.info("daily_plans_expired", count=count, by_world_date=world_now is not None)
        return count


async def expire_short_term_plans(world_now: datetime) -> int:
    """按世界时间批量执行短期计划超期处理；对爽约的用户对话约定写入账号隔离的温和遗憾记忆。

    所有角色复用单次短会话并通过 per-character SAVEPOINT 隔离异常，避免 N 角色开启 N 次独立事务；
    Redis 承诺快键统一合并为单次 `UNLINK` / `DELETE` 批量清理。
    """
    import src.scheduler.loops as loops_mod
    from src.core.character.plan_applier import PlanChangeApplier
    from src.memory.admission import TrustLevel

    redis = runtime.get_redis()
    total = 0
    cleanup_keys: list[str] = []

    async with db.session() as session:
        chars = await loops_mod.CharacterRepository(session).get_active_characters()
        plan_repo = loops_mod.PlanRepository(session)
        for char in chars:
            expired_plans: list[Plan] = []
            try:
                async with savepoint(session):
                    handled = await PlanChangeApplier.remedy_short_term_plans(
                        plan_repo, char.id, world_now, expired_out=expired_plans
                    )
                    # 双向承诺闭环（账号专属隔离）：约定超期爽约时写入该 user_id 的 PersonMemoryEntry
                    # 而非全站共享的 MemoryEpisode，避免跨用户隐私泄漏与传闻扩散
                    for exp_plan in expired_plans:
                        source_uid = str(getattr(exp_plan, "source_user_id", "") or "").strip()
                        if not source_uid:
                            continue
                        platform = "qq" if source_uid.startswith("qq_") else "web"
                        session.add(
                            PersonMemoryEntry(
                                character_id=char.id,
                                user_id=source_uid,
                                platform=platform,
                                content=(
                                    f"原本答应你去「{exp_plan.title}」，"
                                    "结果没来得及按时完成，心里有点愧疚，下次聊天要记得好好道个歉。"
                                ),
                                trust_level=TrustLevel.AGENT_OBSERVED.value,
                                valid_from=datetime.now(UTC),
                            )
                        )
                        cleanup_keys.append(f"plan:commitment_user:{exp_plan.id}")
                    total += handled
            except Exception as e:
                logger.warning(
                    "short_term_remedy_failed",
                    character_id=str(char.id),
                    error=str(e),
                )

    if redis is not None and cleanup_keys:
        try:
            if hasattr(redis, "unlink"):
                await redis.unlink(*cleanup_keys)
            elif len(cleanup_keys) == 1:
                await redis.delete(cleanup_keys[0])
            else:
                try:
                    await redis.delete(*cleanup_keys)
                except TypeError:
                    for key in cleanup_keys:
                        await redis.delete(key)
        except Exception as exc:
            logger.debug("short_term_commitment_keys_cleanup_failed", count=len(cleanup_keys), error=str(exc))

    if total:
        logger.info("short_term_plans_remedied", total=total, world_now=world_now.isoformat())
    return total
