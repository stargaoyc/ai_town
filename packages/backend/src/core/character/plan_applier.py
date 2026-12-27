"""计划变更应用器：负责计划更新、新建去重、进度对账与超期补救。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from structlog import get_logger

from src.actions import DecisionResult
from src.config import settings
from src.core.clock import WORLD_TIMEZONE, parse_world_time
from src.db.models import Plan
from src.db.repositories import PlanRepository

logger = get_logger(__name__)

_PLAN_TYPE_WHITELIST = frozenset({"long_term", "short_term", "daily"})
_PLAN_CREATE_MAX_PER_DECISION = 3

# 事件型计划关键词：一次性事件，deadline 过后直接过期不可顺延
_EVENT_PLAN_KEYWORDS = frozenset(
    {
        "看",
        "去",
        "见",
        "参加",
        "出发",
        "前往",
        "参观",
        "见面",
        "赴",
        "启程",
        "抵达",
        "观看",
        "出席",
    }
)

# 任务型计划关键词（优先级高于事件词）：持续投入型任务，deadline 过后可顺延
_TASK_PLAN_KEYWORDS = frozenset(
    {
        "准备",
        "整理",
        "练习",
        "复习",
        "完成",
        "制作",
        "购买",
        "学习",
        "预习",
        "研究",
        "训练",
        "写",
        "做",
        "收拾",
        "采购",
        "补充",
        "修复",
        "维护",
        "充电",
        "备考",
        "设计",
        "编写",
        "策划",
        "安排",
        "背诵",
        "打扫",
        "烹饪",
    }
)


def _is_event_plan(title: str) -> bool:
    """判断计划是否为事件型（一次性事件，deadline 过后不可补救）

    事件型计划的语义是「在特定时间点发生一次」——错过即失效（如看画展、
    车站见面）。任务型计划是「持续投入直到完成」——可顺延（如整理行李）。

    判定顺序：先命中任务型关键词 → 任务型（可顺延）；再命中事件关键词 →
    事件型。任务型关键词优先，避免「准备明天看画的草稿」这类含事件动词
    的任务被误判为事件型而直接过期。
    """
    if any(kw in title for kw in _TASK_PLAN_KEYWORDS):
        return False
    return any(kw in title for kw in _EVENT_PLAN_KEYWORDS)


class PlanChangeApplier:
    """计划变更应用器：planChanges / createPlanChanges 落库、自动对账与超期补救。"""

    @staticmethod
    async def apply_changes(
        plan_repo: PlanRepository,
        character_id: UUID,
        changes: list[dict[str, Any]],
        *,
        completed_out: list[tuple[UUID, str]] | None = None,
    ) -> None:
        """将 LLM 决策的 planChanges 应用到 plans 表

        LLM 可携带任意 planId，更新必须以 character_id 约束范围防跨角色篡改；
        单条变更失败仅告警，不回滚整个 Action 事务。
        """
        status_map = {"complete": "completed", "abandon": "abandoned", "update": "active"}
        for change in changes:
            if not isinstance(change, dict):
                continue
            try:
                plan_id = UUID(str(change.get("planId") or ""))
            except (ValueError, TypeError):
                logger.warning("plan_change_invalid_id", plan_id=str(change.get("planId")))
                continue

            action_raw = change.get("action")
            updates: dict[str, Any] = {}
            # 仅在 LLM 显式给出 action 时才变更 status：缺省归为 update 会把
            # 只有 planId 的条目错误地「复活」为 active（单测发现的边界缺陷）
            if action_raw is not None:
                mapped = status_map.get(str(action_raw).lower())
                if mapped is not None:
                    updates["status"] = mapped
            progress = change.get("progress")
            if isinstance(progress, int) and not isinstance(progress, bool):
                updates["progress"] = max(0, min(100, progress))
            # 放开 title/priority/deadline 修改——此前计划一经创建
            # 只能动 status/progress，目标漂移后只能废弃重建
            new_title = change.get("title")
            if isinstance(new_title, str) and new_title.strip():
                updates["title"] = new_title.strip()[:200]
            new_priority = change.get("priority")
            if isinstance(new_priority, int) and not isinstance(new_priority, bool):
                updates["priority"] = max(1, min(5, new_priority))
            raw_deadline = change.get("deadline")
            if isinstance(raw_deadline, str) and raw_deadline.strip():
                parsed_deadline = parse_world_time(raw_deadline.strip())
                if parsed_deadline is not None:
                    updates["deadline"] = parsed_deadline
                else:
                    logger.warning("plan_change_invalid_deadline", deadline=raw_deadline)
            if not updates:
                continue

            applied = await plan_repo.update_plan_scoped(plan_id, character_id, **updates)
            if not applied:
                logger.warning("plan_change_target_not_found", plan_id=str(plan_id), character_id=str(character_id))
            elif completed_out is not None and updates.get("status") == "completed":
                completed_out.append((plan_id, str(updates.get("title") or "")))

    @staticmethod
    def normalize_creates(
        changes: list[dict[str, Any]],
        *,
        allow_source_user_id: bool = False,
    ) -> list[dict[str, Any]]:
        """归一化 LLM 新建计划条目：类型白名单/优先级钳制/标题截断/截止日解析

        默认剥离 source_user_id（防 LLM 决策伪造跨用户承诺回信），仅内部可信桥接显式开启。
        """
        normalized: list[dict[str, Any]] = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            title = change.get("title")
            if not isinstance(title, str) or not title.strip():
                logger.warning("plan_create_invalid_title", title=str(title))
                continue
            plan_type = str(change.get("type") or "short_term").lower()
            if plan_type not in _PLAN_TYPE_WHITELIST:
                logger.warning("plan_create_invalid_type", type=plan_type)
                continue
            priority = change.get("priority")
            priority_value = (
                max(1, min(5, priority)) if isinstance(priority, int) and not isinstance(priority, bool) else 3
            )
            deadline: datetime | None = None
            raw_deadline = change.get("deadline")
            if isinstance(raw_deadline, str) and raw_deadline.strip():
                parsed_deadline = parse_world_time(raw_deadline.strip())
                if parsed_deadline is not None:
                    deadline = parsed_deadline
                else:
                    logger.warning("plan_create_invalid_deadline", deadline=raw_deadline)
            description = change.get("description")
            # 0025：制定理由（与 action_records.reason 同源语义，供 auto_complete 对照）
            reason = change.get("reason")
            # 0028：对话承诺来源用户 ID（仅可信内部服务写入，供计划完成后定向异步回信）
            source_user_id: str | None = None
            if allow_source_user_id:
                raw_source_uid = change.get("source_user_id")
                source_user_id = (
                    raw_source_uid.strip()[:100] if isinstance(raw_source_uid, str) and raw_source_uid.strip() else None
                )
            item_out: dict[str, Any] = {
                "title": title.strip()[:200],
                "description": description.strip()[:2000] if isinstance(description, str) else None,
                "reason": reason.strip()[:2000] if isinstance(reason, str) and reason.strip() else None,
                "type": plan_type,
                "priority": priority_value,
                "deadline": deadline,
            }
            if source_user_id is not None:
                item_out["source_user_id"] = source_user_id
            normalized.append(item_out)
        # 上限作用于「有效」条目——非法条目不占名额
        return normalized[:_PLAN_CREATE_MAX_PER_DECISION]

    @staticmethod
    def _char_bigram_overlap(a: str, b: str) -> float:
        """字符二元组 Jaccard 重叠（0-1）：中文无空格分词的轻量相似度"""
        bigrams_a = {a[i : i + 2] for i in range(len(a) - 1)} if len(a) > 1 else {a}
        bigrams_b = {b[i : i + 2] for i in range(len(b) - 1)} if len(b) > 1 else {b}
        union = bigrams_a | bigrams_b
        if not union:
            return 0.0
        return len(bigrams_a & bigrams_b) / len(union)

    @staticmethod
    async def auto_progress(
        plan_repo: PlanRepository,
        character_id: UUID,
        decision: DecisionResult,
        world_time: datetime | None = None,
    ) -> int:
        """启发式计划-行动对账

        对每个 active 计划计算标题与「决策理由+动作名」的二元组重叠，
        达到阈值即推进 delta 百分比。仅当 LLM 本轮未显式汇报该计划的
        进度时生效；推进上限 99——完成语义必须由 LLM 显式 complete 宣告。

        Args:
            plan_repo: 计划仓储
            character_id: 角色 ID
            decision: 本次决策
            world_time: 当前世界时间（可选）。提供时过滤 deadline 已过的计划，
                避免推进过期计划进度（与 auto_complete 的过滤语义一致）。
        """
        # evidence 只用自然语言 reason：action id 是工程标识符（如 move），
        # 参与 bigram 匹配会稀释中文语义重叠
        evidence = (decision.reason or "").strip()
        if not evidence:
            return 0
        explicitly_touched = {
            str(change.get("planId"))
            for change in decision.plan_changes
            if isinstance(change, dict) and change.get("progress") is not None
        }
        advanced = 0
        for plan in await plan_repo.get_active_plans(character_id, world_time=world_time):
            if str(plan.id) in explicitly_touched:
                continue
            overlap = PlanChangeApplier._char_bigram_overlap(plan.title, evidence)
            if overlap < settings.plan_auto_progress_overlap:
                continue
            new_progress = min(99, plan.progress + settings.plan_auto_progress_delta)
            if new_progress <= plan.progress:
                continue
            await plan_repo.update_plan_scoped(plan.id, character_id, progress=new_progress)
            advanced += 1
        if advanced:
            logger.info("plans_auto_progressed", character_id=str(character_id), count=advanced)
        return advanced

    @staticmethod
    async def create_plans(
        plan_repo: PlanRepository,
        character_id: UUID,
        changes: list[dict[str, Any]],
        world_time: datetime | None = None,
        *,
        created_out: list[Any] | None = None,
        allow_source_user_id: bool = False,
    ) -> int:
        """将 LLM 决策的新建计划落库；创建前按标题重叠度与 deadline 时间窗去重（含同批次内去重）。"""
        created = 0
        seen_plans: list[Any] = list(await plan_repo.get_active_plans(character_id, world_time=world_time))
        for fields in PlanChangeApplier.normalize_creates(changes, allow_source_user_id=allow_source_user_id):
            if PlanChangeApplier._is_duplicate(fields, seen_plans):
                logger.info(
                    "plan_create_skipped_duplicate",
                    character_id=str(character_id),
                    title=fields.get("title"),
                )
                continue
            created_plan = await plan_repo.create_plan(character_id, **fields)
            if created_out is not None and created_plan is not None:
                created_out.append(created_plan)
            seen_plans.append(
                created_plan
                if created_plan is not None and hasattr(created_plan, "title")
                else SimpleNamespace(title=fields.get("title", ""), deadline=fields.get("deadline"))
            )
            created += 1
        if created:
            logger.info("plans_created_from_decision", character_id=str(character_id), count=created)
        return created

    @staticmethod
    def _normalize_dt(dt: datetime) -> datetime:
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=WORLD_TIMEZONE)

    @staticmethod
    def _is_duplicate(fields: dict[str, Any], existing: Sequence[Plan]) -> bool:
        """判断新计划是否与现有 active 计划重复（标题相似 + deadline 同时间窗）

        标题 bigram 重叠 < 阈值 → 不同主题，不重复；
        标题相似但 deadline 差超过窗口 → 改期/不同日期的安排，不重复；
        都无 deadline 且标题相似 → 视为重复（长期模糊目标，防 LLM 反复建）。
        """
        title = str(fields.get("title") or "")
        if not title:
            return False
        deadline = fields.get("deadline")
        window = timedelta(hours=settings.plan_create_dedup_window_hours)
        for plan in existing:
            overlap = PlanChangeApplier._char_bigram_overlap(title, plan.title)
            if overlap < settings.plan_create_dedup_overlap:
                continue
            # 标题相似：再比较 deadline 时间窗（统一时区防 naive/aware 相减抛 TypeError）
            if deadline is None and plan.deadline is None:
                return True
            if deadline is not None and plan.deadline is not None:
                gap = abs(PlanChangeApplier._normalize_dt(deadline) - PlanChangeApplier._normalize_dt(plan.deadline))
                if gap <= window:
                    return True
            # 一个有 deadline 一个没有 → 不视为重复（时间语义不同）
        return False

    @staticmethod
    async def auto_complete(
        plan_repo: PlanRepository,
        character_id: UUID,
        decision: DecisionResult,
        location: str | None,
        world_time: datetime,
        *,
        completed_out: list[tuple[UUID, str]] | None = None,
    ) -> int:
        """Action 执行后按行动证据启发式完成匹配的事件型短期/当日计划。"""
        if not settings.plan_auto_complete_enabled:
            return 0
        # evidence 只用自然语言（reason + location）：action id 是工程标识符
        # （如 move/chat_with），参与 bigram 匹配会稀释中文语义重叠
        evidence = f"{decision.reason or ''} {location or ''}".strip()
        if not evidence:
            return 0
        completed = 0
        for plan in await plan_repo.get_active_plans(character_id, world_time=world_time):
            if plan.type == "long_term":
                continue
            # 仅事件型计划可被单次行动完成（看画展/见面等一次即达成）；
            # 任务型计划（准备/整理/练习）需多次行动，单次行动只应推进进度
            # （auto_progress），直接置 completed=100 会错误终结未完成任务。
            if not _is_event_plan(plan.title):
                continue
            overlap = PlanChangeApplier._char_bigram_overlap(plan.title, evidence)
            # 计划 reason 与行动 reason 的互补证据（0025：双文本取最高重叠，
            # 标题短时匹配不足但理由语义对齐的情形可被 reason 兜住）
            if plan.reason:
                reason_overlap = PlanChangeApplier._char_bigram_overlap(plan.reason, evidence)
                overlap = max(overlap, reason_overlap)
            if overlap >= settings.plan_auto_complete_overlap:
                await plan_repo.update_plan_scoped(plan.id, character_id, status="completed", progress=100)
                if completed_out is not None:
                    completed_out.append((plan.id, plan.title))
                completed += 1
                logger.info(
                    "plan_auto_completed",
                    character_id=str(character_id),
                    plan_id=str(plan.id),
                    overlap=overlap,
                    threshold=settings.plan_auto_complete_overlap,
                )
        if completed:
            logger.info("plans_auto_completed_total", character_id=str(character_id), count=completed)
        return completed

    @staticmethod
    async def remedy_short_term_plans(
        plan_repo: PlanRepository,
        character_id: UUID,
        world_now: datetime,
    ) -> int:
        """短期计划超期处理：事件型直接过期，任务型按上限顺延，超出总量按 FIFO 淘汰。"""
        if not settings.plan_remedy_enabled:
            return 0
        norm_now = PlanChangeApplier._normalize_dt(world_now)
        plans = await plan_repo.get_active_short_term(character_id)
        handled = 0
        # 跟踪超限阶段已处理的计划 ID，避免主循环重复处理
        limit_handled_ids: set[UUID] = set()

        # 硬防膨胀：超上限时优先过期已过期计划，避免误伤未到期计划
        over_limit = len(plans) - settings.plan_max_active_short_term
        if over_limit > 0:
            expired_count = 0
            # 第一步：过期已过期的（deadline < norm_now）
            for plan in plans:
                if expired_count >= over_limit:
                    break
                if plan.deadline is not None and PlanChangeApplier._normalize_dt(plan.deadline) < norm_now:
                    await plan_repo.mark_expired(plan.id)
                    handled += 1
                    expired_count += 1
                    limit_handled_ids.add(plan.id)
                    logger.info(
                        "plan_expired_over_limit",
                        character_id=str(character_id),
                        plan_id=str(plan.id),
                        title=plan.title,
                        reason="overdue",
                    )
            # 第二步：仍超限时淘汰最旧未过期（FIFO）
            if expired_count < over_limit:
                for plan in plans:
                    if expired_count >= over_limit:
                        break
                    if plan.deadline is None or PlanChangeApplier._normalize_dt(plan.deadline) >= norm_now:
                        await plan_repo.mark_expired(plan.id)
                        handled += 1
                        expired_count += 1
                        limit_handled_ids.add(plan.id)
                        logger.info(
                            "plan_expired_over_limit",
                            character_id=str(character_id),
                            plan_id=str(plan.id),
                            title=plan.title,
                            reason="fifo",
                        )

        for plan in plans:
            if plan.id in limit_handled_ids:
                continue  # 超限阶段已处理，跳过
            if plan.deadline is None or PlanChangeApplier._normalize_dt(plan.deadline) >= norm_now:
                continue  # 未到期或无限期，保留
            if plan.extend_count >= settings.plan_remedy_max_extends:
                # 顺延已到上限：任务拖了太久仍未完成，强制过期收敛
                await plan_repo.mark_expired(plan.id)
                handled += 1
                logger.info(
                    "plan_expired_max_extends",
                    character_id=str(character_id),
                    plan_id=str(plan.id),
                    title=plan.title,
                    extend_count=plan.extend_count,
                )
                continue
            if _is_event_plan(plan.title):
                # 事件型：错过即失效（画展不会改期）
                await plan_repo.mark_expired(plan.id)
                handled += 1
                logger.info(
                    "plan_expired_event",
                    character_id=str(character_id),
                    plan_id=str(plan.id),
                    title=plan.title,
                )
                continue
            # 任务型：顺延 deadline（同一记录，不新增行）
            new_deadline = world_now + timedelta(hours=settings.plan_remedy_extend_hours)
            await plan_repo.extend_deadline(plan.id, new_deadline)
            handled += 1
            logger.info(
                "plan_remedied_extend",
                character_id=str(character_id),
                plan_id=str(plan.id),
                title=plan.title,
                new_deadline=new_deadline.isoformat(),
                extend_count=plan.extend_count + 1,
            )

        if handled:
            logger.info("plans_remedy_total", character_id=str(character_id), handled=handled)
        return handled
