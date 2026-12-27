"""记忆检索服务 - 向量检索 + 混合排序 + 分层短 TTL 热点缓存。

使用 MemoryRepository.search_hybrid() 实现语义 + 重要性 + 时间衰减 + RRF 词汇重排；
在大规模多角色场景下，对高频重复召回的 `(character_id, query_vec, top_k, query_text)`
提供两级短 TTL 缓存（L1 进程内有界 LRU + L2 跨副本 Redis，默认 20s），降低 PG HNSW 计算峰值。
"""

from __future__ import annotations

import hashlib
import json
import struct
import time
from collections import OrderedDict
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from structlog import get_logger

from src.config import settings
from src.db.repositories import MemoryRepository
from src.llm import LLMClient
from src.observability.metrics import MEMORY_RETRIEVE_CACHE_TOTAL, MEMORY_RETRIEVE_LATENCY

logger = get_logger(__name__)

# L1 进程内短 TTL 热点检索缓存：cache_key -> (expires_monotonic, serialized_rows)
_local_retrieval_cache: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()
_CACHE_KEY_PREFIX = "mem:ret:"
_UUID_FIELDS = frozenset({"id", "character_id"})
_UUID_LIST_FIELDS = frozenset({"related_characters"})
_DATETIME_FIELDS = frozenset({"timestamp", "event_time"})


def _vector_fingerprint(query_vec: list[float]) -> str:
    """将查询向量量化（4 位小数）后生成紧凑指纹，避免微小浮点抖动导致缓存穿透。"""
    hasher = hashlib.blake2b(digest_size=12)
    hasher.update(struct.pack("!I", len(query_vec)))
    for v in query_vec:
        hasher.update(struct.pack("!f", round(float(v), 4)))
    return hasher.hexdigest()


def retrieval_cache_key(
    character_id: UUID,
    query_vec: list[float],
    top_k: int,
    *,
    query_text: str | None = None,
    entity_ids: Sequence[UUID | str] | None = None,
    co_present_character_ids: Sequence[UUID | str] | None = None,
) -> str:
    """构造分层检索缓存键（包含角色分区、top_k、归一化文本、同场/关注实体集合与向量指纹）。"""
    vec_fp = _vector_fingerprint(query_vec)
    norm_text = " ".join((query_text or "").strip().lower().split())[:160]
    text_fp = hashlib.blake2b(norm_text.encode("utf-8"), digest_size=6).hexdigest() if norm_text else "0"
    merged_entities = sorted(
        {str(eid) for eid in (*(entity_ids or ()), *(co_present_character_ids or ())) if eid is not None}
    )
    if merged_entities:
        norm_entities = ",".join(merged_entities)
        ent_fp = hashlib.blake2b(norm_entities.encode("utf-8"), digest_size=4).hexdigest()
    else:
        ent_fp = ""
    suffix = f":{ent_fp}" if ent_fp else ""
    return f"{_CACHE_KEY_PREFIX}{character_id}:{top_k}:{text_fp}:{vec_fp}{suffix}"


def _serialize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将检索行转为纯 JSON 可序列化副本（UUID / UUID 列表 / datetime 归一化）。"""
    out: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {}
        for k, v in row.items():
            if isinstance(v, UUID):
                item[k] = str(v)
            elif isinstance(v, datetime):
                item[k] = v.isoformat()
            elif isinstance(v, list | tuple) and any(isinstance(x, UUID) for x in v):
                item[k] = [str(x) if isinstance(x, UUID) else x for x in v]
            else:
                item[k] = v
        out.append(item)
    return out


def _restore_row_types(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """还原缓存行副本中的 UUID 与 datetime 类型，保持与 search_hybrid 返回契约完全一致。"""
    out: list[dict[str, Any]] = []
    for row in rows:
        copied = dict(row)
        for field in _UUID_FIELDS:
            raw_id = copied.get(field)
            if isinstance(raw_id, str) and raw_id:
                try:
                    copied[field] = UUID(raw_id)
                except ValueError:
                    pass
        for field in _UUID_LIST_FIELDS:
            raw_list = copied.get(field)
            if isinstance(raw_list, list):
                restored_ids: list[Any] = []
                for item in raw_list:
                    if isinstance(item, str) and item:
                        try:
                            restored_ids.append(UUID(item))
                        except ValueError:
                            restored_ids.append(item)
                    else:
                        restored_ids.append(item)
                copied[field] = restored_ids
        for field in _DATETIME_FIELDS:
            raw_ts = copied.get(field)
            if isinstance(raw_ts, str) and raw_ts:
                try:
                    copied[field] = datetime.fromisoformat(raw_ts)
                except ValueError:
                    pass
        out.append(copied)
    return out


def deserialize_retrieval_rows(raw: Any) -> list[dict[str, Any]] | None:
    """反序列化 Redis 缓存的检索结果 JSON 并还原 UUID/datetime；无效或缺失返回 None。"""
    if not raw:
        return None
    try:
        if isinstance(raw, bytes | bytearray):
            parsed = json.loads(raw.decode("utf-8"))
        elif isinstance(raw, str):
            parsed = json.loads(raw)
        elif isinstance(raw, list):
            parsed = raw
        else:
            return None
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, list):
        return None
    dict_rows = [item for item in parsed if isinstance(item, dict)]
    return _restore_row_types(dict_rows)


def _put_local_cache(key: str, serialized_rows: list[dict[str, Any]], ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    max_entries = max(16, int(settings.memory_retrieval_cache_max_entries))
    _local_retrieval_cache[key] = (time.monotonic() + ttl_seconds, serialized_rows)
    _local_retrieval_cache.move_to_end(key)
    while len(_local_retrieval_cache) > max_entries:
        _local_retrieval_cache.popitem(last=False)


def put_local_retrieval_cache(key: str, rows: list[dict[str, Any]]) -> None:
    """将外部（如 L2 Redis pipeline）命中的结果回填 L1 进程内短 TTL LRU 缓存。"""
    ttl = int(settings.memory_retrieval_cache_ttl_seconds)
    if ttl <= 0:
        return
    _put_local_cache(key, _serialize_rows(rows), ttl)


def get_local_retrieval_cache(key: str) -> list[dict[str, Any]] | None:
    """仅查进程内 L1 有界 LRU 短 TTL 缓存（零网络 RTT）。"""
    entry = _local_retrieval_cache.get(key)
    if entry is None:
        return None
    expires_at, payload = entry
    if time.monotonic() >= expires_at:
        _local_retrieval_cache.pop(key, None)
        return None
    _local_retrieval_cache.move_to_end(key)
    return _restore_row_types(payload)


def invalidate_retrieval_cache(character_id: UUID | None = None) -> int:
    """失效本地记忆检索缓存（角色新记忆完成向量化或单测隔离时调用）。"""
    if character_id is None:
        count = len(_local_retrieval_cache)
        _local_retrieval_cache.clear()
        return count
    prefix = f"{_CACHE_KEY_PREFIX}{character_id}:"
    stale_keys = [k for k in _local_retrieval_cache if k.startswith(prefix)]
    for k in stale_keys:
        _local_retrieval_cache.pop(k, None)
    return len(stale_keys)


async def get_cached_retrieval_results(
    redis: Any | None,
    character_id: UUID,
    query_vec: list[float],
    top_k: int = 10,
    *,
    query_text: str | None = None,
    entity_ids: Sequence[UUID | str] | None = None,
    co_present_character_ids: Sequence[UUID | str] | None = None,
) -> list[dict[str, Any]] | None:
    """查询两级短 TTL 记忆检索缓存（先 L1 进程内 LRU，再 L2 跨副本 Redis）。"""
    ttl = int(settings.memory_retrieval_cache_ttl_seconds)
    if ttl <= 0 or not query_vec:
        return None

    key = retrieval_cache_key(
        character_id,
        query_vec,
        top_k,
        query_text=query_text,
        entity_ids=entity_ids,
        co_present_character_ids=co_present_character_ids,
    )
    local_hit = get_local_retrieval_cache(key)
    if local_hit is not None:
        MEMORY_RETRIEVE_CACHE_TOTAL.labels(outcome="hit_local").inc()
        return local_hit

    if redis is not None and hasattr(redis, "get"):
        try:
            raw = await redis.get(key)
            restored = deserialize_retrieval_rows(raw)
            if restored is not None:
                _put_local_cache(key, _serialize_rows(restored), ttl)
                MEMORY_RETRIEVE_CACHE_TOTAL.labels(outcome="hit_redis").inc()
                return restored
        except Exception as exc:
            logger.debug("memory_retrieve_redis_cache_read_failed", error=str(exc))

    return None


async def set_cached_retrieval_results(
    redis: Any | None,
    character_id: UUID,
    query_vec: list[float],
    top_k: int,
    results: list[dict[str, Any]],
    *,
    query_text: str | None = None,
    entity_ids: Sequence[UUID | str] | None = None,
    co_present_character_ids: Sequence[UUID | str] | None = None,
) -> None:
    """将检索结果写入 L1 进程内 LRU 与 L2 跨副本 Redis 短 TTL 缓存。"""
    ttl = int(settings.memory_retrieval_cache_ttl_seconds)
    if ttl <= 0 or not query_vec:
        return
    key = retrieval_cache_key(
        character_id,
        query_vec,
        top_k,
        query_text=query_text,
        entity_ids=entity_ids,
        co_present_character_ids=co_present_character_ids,
    )
    serialized = _serialize_rows(results)
    _put_local_cache(key, serialized, ttl)
    if redis is not None and hasattr(redis, "set"):
        try:
            await redis.set(key, json.dumps(serialized, ensure_ascii=False, separators=(",", ":")), ex=ttl)
        except Exception as exc:
            logger.debug("memory_retrieve_redis_cache_write_failed", error=str(exc))


class RetrievalService:
    """记忆检索服务（带 L1 进程内 LRU + L2 跨副本 Redis 短 TTL 分层缓存）。"""

    def __init__(self, llm: LLMClient, repo: MemoryRepository, *, redis: Any | None = None):
        self.llm = llm
        self.repo = repo
        self.redis = redis

    async def search(
        self,
        character_id: UUID,
        query: str,
        top_k: int = 10,
        *,
        co_present_character_ids: Sequence[UUID | str] | None = None,
    ) -> list[dict[str, Any]]:
        """检索相关记忆（向量召回 + 混合排序 + RRF 词汇/同场轻图跳边重排）。"""
        query_vec = await self.llm.embed(query)
        return await self.search_with_vec(
            character_id,
            query_vec,
            top_k,
            query_text=query,
            co_present_character_ids=co_present_character_ids,
        )

    async def search_with_vec(
        self,
        character_id: UUID,
        query_vec: list[float],
        top_k: int = 10,
        *,
        query_text: str | None = None,
        entity_ids: Sequence[UUID | str] | None = None,
        co_present_character_ids: Sequence[UUID | str] | None = None,
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        """以现成查询向量执行多智能体轻图混合检索，支持两级短 TTL 缓存命中并统一采集检索延迟指标。"""
        start_perf = time.perf_counter()
        ttl = int(settings.memory_retrieval_cache_ttl_seconds)
        should_cache = use_cache and ttl > 0 and bool(query_vec)
        if should_cache:
            cached = await get_cached_retrieval_results(
                self.redis,
                character_id,
                query_vec,
                top_k,
                query_text=query_text,
                entity_ids=entity_ids,
                co_present_character_ids=co_present_character_ids,
            )
            if cached is not None:
                MEMORY_RETRIEVE_LATENCY.observe(time.perf_counter() - start_perf)
                return cached
            MEMORY_RETRIEVE_CACHE_TOTAL.labels(outcome="miss").inc()

        search_kwargs: dict[str, Any] = {}
        if query_text:
            search_kwargs["query_text"] = query_text
        if entity_ids:
            search_kwargs["entity_ids"] = entity_ids
        if co_present_character_ids:
            search_kwargs["co_present_character_ids"] = co_present_character_ids
        try:
            results = await self.repo.search_hybrid(character_id, query_vec, top_k, **search_kwargs)
        except TypeError:
            # 兼容只接收旧签名的轻量测试替身
            search_kwargs.pop("co_present_character_ids", None)
            try:
                results = await self.repo.search_hybrid(character_id, query_vec, top_k, **search_kwargs)
            except TypeError:
                search_kwargs.pop("entity_ids", None)
                results = await self.repo.search_hybrid(character_id, query_vec, top_k, **search_kwargs)
        MEMORY_RETRIEVE_LATENCY.observe(time.perf_counter() - start_perf)

        if should_cache:
            await set_cached_retrieval_results(
                self.redis,
                character_id,
                query_vec,
                top_k,
                results,
                query_text=query_text,
                entity_ids=entity_ids,
                co_present_character_ids=co_present_character_ids,
            )

        logger.debug(
            "memory_search_completed",
            character_id=str(character_id),
            count=len(results),
        )
        return results
