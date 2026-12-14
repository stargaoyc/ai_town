"""记忆检索服务 - 向量检索 + 混合排序

使用 MemoryRepository.search_hybrid() 实现语义 + 重要性 + 时间衰减排序
"""

import time
from typing import Any
from uuid import UUID

from structlog import get_logger

from src.db.repositories import MemoryRepository
from src.llm import LLMClient
from src.observability.metrics import MEMORY_RETRIEVE_LATENCY

logger = get_logger(__name__)


class RetrievalService:
    """记忆检索服务"""

    def __init__(self, llm: LLMClient, repo: MemoryRepository):
        self.llm = llm
        self.repo = repo

    async def search(
        self,
        character_id: UUID,
        query: str,
        top_k: int = 10,
    ) -> list[dict[str, Any]]:
        """检索相关记忆（向量召回 + 混合排序 + RRF 词汇重排）。"""
        start_perf = time.perf_counter()
        query_vec = await self.llm.embed(query)
        results = await self.search_with_vec(character_id, query_vec, top_k, query_text=query)
        MEMORY_RETRIEVE_LATENCY.observe(time.perf_counter() - start_perf)
        return results

    async def search_with_vec(
        self,
        character_id: UUID,
        query_vec: list[float],
        top_k: int = 10,
        *,
        query_text: str | None = None,
    ) -> list[dict[str, Any]]:
        """以现成查询向量执行混合检索，支持同一轮 Tick 内跨记忆/反思复用向量。"""
        if query_text:
            results = await self.repo.search_hybrid(character_id, query_vec, top_k, query_text=query_text)
        else:
            results = await self.repo.search_hybrid(character_id, query_vec, top_k)

        logger.debug(
            "memory_search_completed",
            character_id=str(character_id),
            count=len(results),
        )
        return results
