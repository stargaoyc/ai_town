"""Person Memory 会话轮次防抖缓冲与同键串行落库控制。

按 `(character_id, user_id)` 合并短时间连发的多轮对话后再触发 LLM 事实抽取：
- 睡眠等待态（`_debounce_tasks`）与落库在途态（`_inflight_tasks`）分层追踪，
  确保「重新认识」重置或删角时能同时取消等待中与在途抽取任务，杜绝旧结果回写复活；
- 每个 `(character_id, user_id)` 通过独立 `asyncio.Lock` 串行化 `update_memory()`，
  防止高频连发触发硬上限刷盘与在途任务并发重叠写入。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import UUID

from src.config import settings

if TYPE_CHECKING:
    from src.memory.person_memory_service import PersonMemoryService

_DebounceKey = tuple[UUID, str]
_TurnEntry = tuple[str, str, UUID | None]

# 待刷盘对话缓冲、防抖等待任务与在途落库任务句柄
_debounce_buffers: dict[_DebounceKey, list[_TurnEntry]] = {}
_debounce_tasks: dict[_DebounceKey, asyncio.Task[Any]] = {}
_inflight_tasks: dict[_DebounceKey, set[asyncio.Task[Any]]] = {}
_key_locks: dict[_DebounceKey, asyncio.Lock] = {}

# 缓冲硬上限：达到轮数或字符上限立即刷盘，防止高频连续聊天饿死抽取并触发截断丢事实
_MAX_DEBOUNCE_TURNS = 8
_MAX_DEBOUNCE_USER_CHARS = 700


def _get_key_lock(key: _DebounceKey) -> asyncio.Lock:
    lock = _key_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _key_locks[key] = lock
    return lock


def _cleanup_key_state(key: _DebounceKey, task: asyncio.Task[Any] | None) -> None:
    """回收已完成的句柄与空闲锁，避免长运行进程累积无效键。"""
    if task is not None and _debounce_tasks.get(key) is task:
        _debounce_tasks.pop(key, None)
    inflight = _inflight_tasks.get(key)
    if inflight is not None:
        if task is not None:
            inflight.discard(task)
        if not inflight:
            _inflight_tasks.pop(key, None)
    lock = _key_locks.get(key)
    if (
        lock is not None
        and not lock.locked()
        and key not in _debounce_tasks
        and key not in _inflight_tasks
        and key not in _debounce_buffers
    ):
        _key_locks.pop(key, None)


def cancel_pending_person_memory_debounce(character_id: UUID, user_id: str) -> bool:
    """取消并清空指定 `(character_id, user_id)` 全部等待中与在途抽取任务，防止重置记忆后旧对话复活。"""
    key = (character_id, user_id)
    had_pending = bool(_debounce_buffers.pop(key, None))

    pending_task = _debounce_tasks.pop(key, None)
    if pending_task is not None and not pending_task.done():
        pending_task.cancel()
        had_pending = True

    inflight = _inflight_tasks.pop(key, None)
    if inflight:
        for task in list(inflight):
            if not task.done():
                task.cancel()
                had_pending = True

    _cleanup_key_state(key, None)
    return had_pending


def cancel_character_person_memory_debounces(character_id: UUID) -> int:
    """删除角色时清空该角色名下全部等待中与在途的 Person Memory 抽取任务。"""
    target_keys = [
        k for k in set(_debounce_buffers) | set(_debounce_tasks) | set(_inflight_tasks) if k[0] == character_id
    ]
    cancelled = 0
    for cid, uid in target_keys:
        if cancel_pending_person_memory_debounce(cid, uid):
            cancelled += 1
    return cancelled


def schedule_debounced_person_memory_update(
    *,
    service: PersonMemoryService,
    character_id: UUID,
    character_name: str,
    user_id: str,
    platform: str,
    user_message: str,
    character_reply: str,
    source_message_id: UUID | None = None,
    debounce_seconds: float | None = None,
) -> asyncio.Task[Any]:
    """按配置窗口防抖合并连续对话并串行抽取 Person Memory（0 秒时同样受按 key 串行锁与取消机制保护）。"""
    from src.core.background import spawn_background

    key = (character_id, user_id)
    delay = settings.person_memory_debounce_seconds if debounce_seconds is None else debounce_seconds
    if delay <= 0:

        async def _run_immediate() -> None:
            current = asyncio.current_task()
            try:
                async with _get_key_lock(key):
                    await service.update_memory(
                        character_id=character_id,
                        character_name=character_name,
                        user_id=user_id,
                        platform=platform,
                        user_message=user_message,
                        character_reply=character_reply,
                        source_message_id=source_message_id,
                    )
            finally:
                _cleanup_key_state(key, current)

        immediate_task = spawn_background(_run_immediate(), name=f"person_memory_update:{character_id}:{user_id}")
        _inflight_tasks.setdefault(key, set()).add(immediate_task)
        return immediate_task

    buf = _debounce_buffers.setdefault(key, [])
    buf.append((user_message, character_reply, source_message_id))

    # 仅取消处于等待计时中的旧任务；已进入 _inflight_tasks 的在途落库任务保持运行，由按 key 锁串行衔接
    prev_task = _debounce_tasks.get(key)
    if prev_task is not None and not prev_task.done():
        prev_task.cancel()

    buffered_user_chars = sum(len(u) for u, _r, _mid in buf)
    flush_immediately = len(buf) >= _MAX_DEBOUNCE_TURNS or buffered_user_chars >= _MAX_DEBOUNCE_USER_CHARS

    async def _flush_after_delay() -> None:
        current = asyncio.current_task()
        try:
            if not flush_immediately:
                await asyncio.sleep(delay)
            # 无 await 间隙同步转移句柄至 _inflight_tasks：新消息不再误杀在途落库，且重置/删角仍全程可取消
            if current is not None:
                _inflight_tasks.setdefault(key, set()).add(current)
            if _debounce_tasks.get(key) is current:
                _debounce_tasks.pop(key, None)

            async with _get_key_lock(key):
                turns = _debounce_buffers.pop(key, [])
                if not turns:
                    return
                merged_user = "\n".join(u for u, _r, _mid in turns)[-800:]
                merged_reply = "\n".join(r for _u, r, _mid in turns)[-800:]
                latest_msg_id = next((mid for _u, _r, mid in reversed(turns) if mid is not None), None)
                await service.update_memory(
                    character_id=character_id,
                    character_name=character_name,
                    user_id=user_id,
                    platform=platform,
                    user_message=merged_user,
                    character_reply=merged_reply,
                    source_message_id=latest_msg_id,
                )
        finally:
            _cleanup_key_state(key, current)

    task = spawn_background(_flush_after_delay(), name=f"person_memory_debounce:{character_id}:{user_id}")
    _debounce_tasks[key] = task
    return task
