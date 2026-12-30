"""独立仿真与后台维护 Worker 进程入口（python -m src.worker）。

职责分工：
- 所有分片：运行所属分片的 Virtual Actor 仿真循环、EmbeddingWorker、OutboxRelay、
  以及跨副本配置订阅（DomainEventSubscriber）。
- 主分片（simulation_shard_index == 0）：额外承载集群级单例任务（WorldEngine、
  PartitionScheduler、日记、每日计划、生命周期清理、对账与 HNSW 重建）。
"""

from __future__ import annotations

import asyncio
import signal
from contextlib import suppress

from redis.asyncio import Redis
from sqlalchemy import text
from structlog import get_logger

from src import runtime
from src.actions import ActionRegistry, register_all, resolve_world_pack_paths
from src.config import settings
from src.config_runtime import load_runtime_config
from src.core import WorldEngine
from src.core.background import shutdown_background_tasks, spawn_background
from src.core.character import CharacterTickEngine
from src.core.outbox_relay import OutboxRelay
from src.core.rehydration import rehydrate_states
from src.cost_control import set_budget_manager, set_circuit_breaker
from src.db.embedding_dim_sync import sync_embedding_dim
from src.db.session import db
from src.llm import LLMClient, PromptTemplates
from src.memory.embedding_worker import EmbeddingWorker
from src.messaging.event_subscriber import DomainEventSubscriber
from src.messaging.proactive_sharing import run_tick_proactive_share
from src.modules import DurationCalculator, MovementSystem, SceneLoader, ScheduleSystem
from src.observability import setup_langfuse, setup_logging, setup_tracing
from src.observability.langfuse_tracing import flush_langfuse
from src.observability.metrics import ACTIVE_CHARACTERS, LLM_DAILY_BUDGET_USD, REDIS_CONNECTED
from src.scheduler import PartitionScheduler
from src.scheduler.loops import (
    character_tick_loop,
    daily_plan_loop,
    diary_scheduler_loop,
    hnsw_reindex_loop,
    memory_retention_loop,
    person_memory_compaction_loop,
    person_memory_heat_decay_loop,
    reconciliation_loop,
    redis_health_loop,
)
from src.security.startup_checks import check_default_secrets, check_embedding_dim, probe_embedding_dimension

logger = get_logger(__name__)


async def run_worker() -> None:
    """初始化基础设施并常驻运行仿真与维护任务，收到终止信号后优雅停机。"""
    setup_logging(log_level=settings.log_level, log_format=settings.log_format)
    setup_tracing(None)
    setup_langfuse()
    check_default_secrets()

    is_primary_shard = settings.simulation_shard_index == 0

    if settings.worker_metrics_port > 0:
        from prometheus_client import start_http_server

        start_http_server(settings.worker_metrics_port)
        logger.info("worker_metrics_server_started", port=settings.worker_metrics_port)

    redis: Redis | None = None
    llm: LLMClient | None = None
    event_subscriber: DomainEventSubscriber | None = None
    embedding_worker: EmbeddingWorker | None = None
    outbox_relay: OutboxRelay | None = None
    partition_scheduler: PartitionScheduler | None = None
    world_engine: WorldEngine | None = None

    try:
        redis = Redis.from_url(settings.redis_url, decode_responses=True)
        await redis.ping()
        runtime.set_redis(redis)
        REDIS_CONNECTED.set(1)

        try:
            await load_runtime_config(redis)
        except Exception as exc:
            logger.warning("worker_runtime_config_load_failed", error=str(exc))

        set_budget_manager(redis, daily_budget_usd=settings.llm_daily_budget_usd)
        set_circuit_breaker(
            redis,
            failure_threshold=settings.llm_circuit_breaker_threshold,
            recovery_timeout=settings.llm_circuit_breaker_recovery_timeout,
            probe_timeout=settings.llm_circuit_breaker_probe_timeout,
        )
        LLM_DAILY_BUDGET_USD.set(settings.llm_daily_budget_usd)

        if is_primary_shard:
            if settings.partition_scheduler_enabled:
                try:
                    async with db.session() as session:
                        await session.execute(text("SELECT pre_create_partitions(3);"))
                    logger.info("worker_partitions_pre_created", months_ahead=3)
                except Exception as exc:
                    logger.warning("worker_partition_pre_create_failed", error=str(exc))
            await sync_embedding_dim(db.session)
        await check_embedding_dim(db.session)

        llm = LLMClient()
        prompts = PromptTemplates()
        runtime.set_llm(llm)
        runtime.set_prompts(prompts)
        runtime.set_proactive_share_handler(run_tick_proactive_share)
        await probe_embedding_dimension(llm)

        scene_loader = SceneLoader(redis)
        world_pack = resolve_world_pack_paths()
        scenes_path = world_pack.scenes_yaml
        map_path = world_pack.world_map_yaml
        if scenes_path.exists() and map_path.exists():
            await scene_loader.load_from_files(scenes_path, map_path)
        runtime.set_scene_loader(scene_loader)
        runtime.set_schedule_system(ScheduleSystem())
        runtime.set_duration_calculator(DurationCalculator())
        runtime.set_movement_system(MovementSystem(scene_loader))

        # 在 SceneLoader 就绪后由主分片回灌 Redis 角色热态与全量场景占用（含空场景清零）
        if is_primary_shard:
            await rehydrate_states(redis)

        registry = ActionRegistry(scene_loader=scene_loader)
        register_all(registry)
        runtime.set_registry(registry)

        # 所有分片订阅配置热同步与管理指令（世界指令由 Leader 守卫，角色指令按分片归属路由）
        event_subscriber = DomainEventSubscriber(
            redis,
            handle_shares=False,
            handle_admin_commands=True,
        )
        spawn_background(event_subscriber.run(), name="worker_event_subscriber")

        embedding_worker = EmbeddingWorker(session_factory=db.session, llm_client=llm, batch_size=20, poll_interval=5.0)
        spawn_background(embedding_worker.run(), name="embedding_worker")
        runtime.set_embedding_worker(embedding_worker)

        outbox_relay = OutboxRelay(session_factory=db.session, redis=redis, batch_size=50, poll_interval=1.0)
        spawn_background(outbox_relay.run(), name="outbox_relay")

        character_engine = CharacterTickEngine(redis=redis, registry=registry, llm=llm, prompts=prompts)
        runtime.set_character_engine(character_engine)
        spawn_background(character_tick_loop(), name="character_tick_loop")
        spawn_background(redis_health_loop(), name="redis_health_loop")

        # 集群级单例维护任务仅在主分片（shard 0）运行，避免多分片并发冲突
        if is_primary_shard:
            try:
                from src.db.repositories import CharacterRepository

                async with db.session() as session:
                    active_chars = await CharacterRepository(session).get_active_characters()
                ACTIVE_CHARACTERS.set(len(active_chars))
            except Exception as exc:
                logger.warning("worker_active_characters_metric_failed", error=str(exc))
            if settings.partition_scheduler_enabled:
                partition_scheduler = PartitionScheduler()
                await partition_scheduler.start()
                runtime.set_partition_scheduler(partition_scheduler)

            world_engine = WorldEngine(redis)
            await world_engine.start()
            runtime.set_world_engine(world_engine)

            spawn_background(diary_scheduler_loop(), name="diary_scheduler_loop")
            spawn_background(daily_plan_loop(), name="daily_plan_loop")
            spawn_background(person_memory_heat_decay_loop(), name="person_memory_heat_decay_loop")
            spawn_background(memory_retention_loop(), name="memory_retention_loop")
            spawn_background(person_memory_compaction_loop(), name="person_memory_compaction_loop")
            spawn_background(reconciliation_loop(), name="reconciliation_loop")
            if settings.hnsw_reindex_enabled:
                spawn_background(hnsw_reindex_loop(), name="hnsw_reindex_loop")

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop_event.set)

        logger.info(
            "ai_town_worker_started",
            shard_index=settings.simulation_shard_index,
            shard_total=settings.simulation_shard_total,
            primary_shard=is_primary_shard,
        )
        await stop_event.wait()
    finally:
        logger.info("ai_town_worker_shutting_down")
        flush_langfuse()
        # 先停生产侧（WorldEngine / 分区调度器），再停消费侧与后台循环，确保中途启动失败或停机零泄漏
        if world_engine is not None:
            await world_engine.stop()
        if partition_scheduler is not None:
            await partition_scheduler.stop()
        if outbox_relay is not None:
            await outbox_relay.stop()
        if embedding_worker is not None:
            await embedding_worker.stop()
        if event_subscriber is not None:
            await event_subscriber.stop()
        await shutdown_background_tasks()
        if llm is not None:
            await llm.close()
            runtime.set_llm(None)
        await db.engine.dispose()
        if redis is not None:
            await redis.close()
            runtime.set_redis(None)


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
