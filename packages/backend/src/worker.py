"""独立仿真与后台维护 Worker 进程入口（python -m src.worker）。

将 WorldEngine、Virtual Actor 仿真循环、EmbeddingWorker、分区调度器与
生命周期治理循环从无状态 API 进程剥离，支持独立扩缩容与分片运行。
"""

from __future__ import annotations

import asyncio
import signal
from contextlib import suppress

from redis.asyncio import Redis
from structlog import get_logger

from src import runtime
from src.actions import ActionRegistry, register_all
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
from src.messaging.proactive_sharing import run_tick_proactive_share
from src.modules import DurationCalculator, MovementSystem, SceneLoader, ScheduleSystem
from src.observability import setup_langfuse, setup_logging
from src.observability.langfuse_tracing import flush_langfuse
from src.observability.metrics import LLM_DAILY_BUDGET_USD, REDIS_CONNECTED
from src.paths import find_project_root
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
    setup_langfuse()
    check_default_secrets()

    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    await redis.ping()
    runtime.set_redis(redis)
    REDIS_CONNECTED.set(1)

    with suppress(Exception):
        await load_runtime_config(redis)

    set_budget_manager(redis, daily_budget_usd=settings.llm_daily_budget_usd)
    set_circuit_breaker(
        redis,
        failure_threshold=settings.llm_circuit_breaker_threshold,
        recovery_timeout=settings.llm_circuit_breaker_recovery_timeout,
        probe_timeout=settings.llm_circuit_breaker_probe_timeout,
    )
    LLM_DAILY_BUDGET_USD.set(settings.llm_daily_budget_usd)

    await rehydrate_states(redis)
    await sync_embedding_dim(db.session)
    await check_embedding_dim(db.session)

    llm = LLMClient()
    prompts = PromptTemplates()
    runtime.set_llm(llm)
    runtime.set_prompts(prompts)
    runtime.set_proactive_share_handler(run_tick_proactive_share)
    await probe_embedding_dimension(llm)

    scene_loader = SceneLoader(redis)
    project_root = find_project_root()
    scenes_path = project_root / "configs" / "scenes.yaml"
    map_path = project_root / "configs" / "world-map.yaml"
    if scenes_path.exists() and map_path.exists():
        await scene_loader.load_from_files(scenes_path, map_path)
    runtime.set_scene_loader(scene_loader)
    runtime.set_schedule_system(ScheduleSystem())
    runtime.set_duration_calculator(DurationCalculator())
    runtime.set_movement_system(MovementSystem(scene_loader))

    registry = ActionRegistry(scene_loader=scene_loader)
    register_all(registry)
    runtime.set_registry(registry)

    embedding_worker = EmbeddingWorker(session_factory=db.session, llm_client=llm, batch_size=20, poll_interval=5.0)
    spawn_background(embedding_worker.run(), name="embedding_worker")
    runtime.set_embedding_worker(embedding_worker)

    outbox_relay = OutboxRelay(session_factory=db.session, redis=redis, batch_size=50, poll_interval=1.0)
    spawn_background(outbox_relay.run(), name="outbox_relay")

    partition_scheduler = PartitionScheduler()
    await partition_scheduler.start()
    runtime.set_partition_scheduler(partition_scheduler)

    world_engine = WorldEngine(redis)
    await world_engine.start()
    runtime.set_world_engine(world_engine)

    character_engine = CharacterTickEngine(redis=redis, registry=registry, llm=llm, prompts=prompts)
    runtime.set_character_engine(character_engine)

    spawn_background(character_tick_loop(), name="character_tick_loop")
    spawn_background(diary_scheduler_loop(), name="diary_scheduler_loop")
    spawn_background(daily_plan_loop(), name="daily_plan_loop")
    spawn_background(person_memory_heat_decay_loop(), name="person_memory_heat_decay_loop")
    spawn_background(memory_retention_loop(), name="memory_retention_loop")
    spawn_background(person_memory_compaction_loop(), name="person_memory_compaction_loop")
    spawn_background(reconciliation_loop(), name="reconciliation_loop")
    spawn_background(redis_health_loop(), name="redis_health_loop")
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
    )
    try:
        await stop_event.wait()
    finally:
        logger.info("ai_town_worker_shutting_down")
        flush_langfuse()
        await shutdown_background_tasks()
        await partition_scheduler.stop()
        await outbox_relay.stop()
        await embedding_worker.stop()
        await world_engine.stop()
        await llm.close()
        await db.engine.dispose()
        await redis.close()


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
