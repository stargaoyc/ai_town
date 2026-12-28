"""异步 Embedding Worker

后台批量处理 materialized=false 的记忆，生成 embedding 向量。
解决"每个 Tick 调用 LLM API 生成 embedding 阻塞主循环"的问题。

运行方式：
    uv run python -m src.memory.embedding_worker

或集成到 FastAPI 后台任务（lifespan 中启动）。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.repositories.memory_repo import MemoryRepository
from src.llm.client import LLMClient
from src.observability.tracing import trace_span

logger = structlog.get_logger(__name__)

# 类型别名：异步会话工厂
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class EmbeddingWorker:
    """异步 Embedding 生成 Worker

    职责：
    1. 定期拉取 materialized=false 的记忆（FOR UPDATE SKIP LOCKED）
    2. 批量调用 LLM embedding API（数组输入，单次往返产出整批向量）
    3. 更新记忆的 embedding 字段并标记 materialized=true

    并发安全：
    - 使用 SKIP LOCKED 跳过被其他 worker 锁定的行
    - 支持多 worker 实例并行处理
    """

    def __init__(
        self,
        session_factory: SessionFactory,
        llm_client: LLMClient,
        batch_size: int = 20,
        poll_interval: float = 5.0,
    ):
        """
        Args:
            session_factory: 异步会话工厂（db.session 的 context manager）
            llm_client: LLM 客户端（用于 embedding）
            batch_size: 每批拉取数量
            poll_interval: 轮询间隔（秒）
        """
        self.session_factory = session_factory
        self.llm_client = llm_client
        self.batch_size = batch_size
        self.poll_interval = poll_interval
        self._running = False
        self._last_batch_had_no_progress = False

    async def run(self) -> None:
        """启动 worker 主循环"""
        self._running = True
        logger.info(
            "embedding_worker_started",
            batch_size=self.batch_size,
            poll_interval=self.poll_interval,
        )

        while self._running:
            try:
                processed = await self._process_batch()
                if processed == 0 or self._last_batch_had_no_progress:
                    # 无待处理记忆，或整批因上游故障/熔断无进展时休眠，防止零延迟空转打爆下游与耗尽重试额度
                    await asyncio.sleep(self.poll_interval)
            except Exception as e:
                logger.error("embedding_worker_error", error=str(e), exc_info=True)
                await asyncio.sleep(self.poll_interval)

    async def stop(self) -> None:
        """停止 worker"""
        self._running = False
        logger.info("embedding_worker_stopped")

    @trace_span("embedding.batch")
    async def _process_batch(self) -> int:
        """处理一批未向量化的记忆

        本批全部文本一次性走数组输入 API（llm_client.embed_batch），
        单次往返产出全部向量；逐行去重/落库/失败 3 环路语义保持与旧逐条版本一致。

        Returns:
            本批处理的记忆数量
        """
        from src.observability.metrics import EMBEDDING_BATCH_DURATION, EMBEDDING_EPISODES_TOTAL

        start = time.perf_counter()

        # 阶段一（短会话）：通过 DB Lease（next_retry_at 临时租约）认领一批待向量化记忆并立即释放 DB 连接；
        # 兼容仅实现 fetch_unmaterialized 的轻量测试替身。
        snapshots: list[tuple[Any, Any, str, Any, int]] = []
        async with self.session_factory() as claim_session:
            claim_repo = MemoryRepository(claim_session)
            if hasattr(claim_repo, "claim_unmaterialized"):
                episodes = await claim_repo.claim_unmaterialized(limit=self.batch_size)
            else:
                episodes = await claim_repo.fetch_unmaterialized(limit=self.batch_size)
            if not episodes:
                return 0
            snapshots = [
                (ep.id, ep.character_id, ep.content, ep.timestamp, int(getattr(ep, "fail_count", 0) or 0))
                for ep in episodes
            ]
            await claim_session.commit()

        logger.info("embedding_batch_start", count=len(snapshots))

        self._last_batch_had_no_progress = False

        # 阶段二（事务外）：单次数组往返调用 Embedding API，零数据库连接与行锁占用
        texts = [content for _eid, _cid, content, _ts, _fc in snapshots]
        batch_embeddings: list[list[float]] | None
        batch_error: str | None = None
        try:
            batch_embeddings = await self.llm_client.embed_batch(texts)
        except Exception as e:
            from src.cost_control import BudgetExceeded, CircuitOpen

            if isinstance(e, BudgetExceeded | CircuitOpen):
                # 预算耗尽或上游熔断属于基础设施暂缓，而非单条毒丸记忆：不消耗 fail_count（已有 120s 租约退避）
                self._last_batch_had_no_progress = True
                logger.warning(
                    "embedding_batch_deferred_infra",
                    count=len(snapshots),
                    reason=type(e).__name__,
                    error=str(e),
                )
                return 0
            batch_embeddings = None
            batch_error = str(e)

        # 阶段三（短会话）：逐行去重并落库向量或退避记账
        success_count = 0
        failed_count = 0
        circuit_break_count = 0
        dedup_count = 0
        updated_char_ids: set[Any] = set()
        async with self.session_factory() as write_session:
            repo = MemoryRepository(write_session)
            has_savepoint = hasattr(write_session, "begin_nested")
            for i, (ep_id, ep_char_id, _content, ep_ts, ep_fail_count) in enumerate(snapshots):
                try:
                    if batch_embeddings is None:
                        raise RuntimeError(f"embedding_batch_failed: {batch_error}")
                    if i >= len(batch_embeddings) or not batch_embeddings[i]:
                        raise RuntimeError(
                            f"embedding_batch_size_mismatch: expected {len(snapshots)}, got {len(batch_embeddings)}"
                        )
                    embedding = batch_embeddings[i]
                    is_dup = False
                    # 单条写入使用 SAVEPOINT 隔离，防止某条 SQL 错误导致整个事务 aborted 并连带破坏整批失败记账
                    if has_savepoint:
                        async with write_session.begin_nested():
                            if settings.memory_dedup_enabled:
                                is_dup = await repo.find_paraphrase_duplicate(
                                    character_id=ep_char_id,
                                    embedding=embedding,
                                    before_ts=ep_ts,
                                    window_hours=settings.memory_dedup_window_hours,
                                    similarity_threshold=settings.memory_dedup_similarity_threshold,
                                )
                                if is_dup:
                                    await repo.mark_duplicate(ep_id, ep_char_id)
                            if not is_dup:
                                await repo.update_embedding(
                                    episode_id=ep_id,
                                    character_id=ep_char_id,
                                    embedding=embedding,
                                )
                    else:
                        if settings.memory_dedup_enabled:
                            is_dup = await repo.find_paraphrase_duplicate(
                                character_id=ep_char_id,
                                embedding=embedding,
                                before_ts=ep_ts,
                                window_hours=settings.memory_dedup_window_hours,
                                similarity_threshold=settings.memory_dedup_similarity_threshold,
                            )
                            if is_dup:
                                await repo.mark_duplicate(ep_id, ep_char_id)
                        if not is_dup:
                            await repo.update_embedding(
                                episode_id=ep_id,
                                character_id=ep_char_id,
                                embedding=embedding,
                            )
                    if is_dup:
                        dedup_count += 1
                        from src.observability.metrics import MEMORY_DEDUP_TOTAL

                        MEMORY_DEDUP_TOTAL.labels(kind="paraphrase").inc()
                        continue
                    success_count += 1
                    updated_char_ids.add(ep_char_id)
                except Exception as e:
                    failed_count += 1
                    try:
                        if has_savepoint:
                            async with write_session.begin_nested():
                                await repo.mark_embedding_failed(
                                    episode_id=ep_id,
                                    character_id=ep_char_id,
                                    error=str(e),
                                )
                        else:
                            await repo.mark_embedding_failed(
                                episode_id=ep_id,
                                character_id=ep_char_id,
                                error=str(e),
                            )
                    except Exception as mark_exc:
                        logger.warning(
                            "embedding_mark_failed_error",
                            episode_id=str(ep_id),
                            character_id=str(ep_char_id),
                            error=str(mark_exc),
                        )
                    if ep_fail_count + 1 >= 5:
                        circuit_break_count += 1
                    logger.error(
                        "embedding_failed",
                        episode_id=str(ep_id),
                        character_id=str(ep_char_id),
                        error=str(e),
                        fail_count=ep_fail_count + 1,
                        circuit_broken=ep_fail_count + 1 >= 5,
                    )

            await write_session.commit()

        if updated_char_ids:
            from src.memory.retrieval_service import invalidate_retrieval_cache

            for cid in updated_char_ids:
                invalidate_retrieval_cache(cid)

        self._last_batch_had_no_progress = success_count == 0 and dedup_count == 0 and failed_count > 0
        EMBEDDING_EPISODES_TOTAL.labels(status="success").inc(success_count)
        EMBEDDING_EPISODES_TOTAL.labels(status="failed").inc(failed_count)
        EMBEDDING_EPISODES_TOTAL.labels(status="deduped").inc(dedup_count)
        EMBEDDING_BATCH_DURATION.observe(time.perf_counter() - start)

        logger.info(
            "embedding_batch_done",
            count=len(snapshots),
            success=success_count,
            failed=failed_count,
            circuit_broken=circuit_break_count,
            deduped=dedup_count,
        )
        return len(snapshots)


# === 独立运行入口 ===


async def main() -> None:
    """独立运行 embedding worker"""
    from src.db.session import db
    from src.llm.client import LLMClient

    llm = LLMClient()
    worker = EmbeddingWorker(
        session_factory=db.session,
        llm_client=llm,
        batch_size=20,
        poll_interval=5.0,
    )

    try:
        await worker.run()
    except KeyboardInterrupt:
        await worker.stop()
    finally:
        await llm.close()
        await db.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
