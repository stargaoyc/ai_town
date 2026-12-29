"""Person Memory 会话轮次防抖缓冲模块（自 person_memory_service.py 抽离以控文件规模）。

按 (character_id, user_id) 合并短时间连发的多轮对话后统一触发一次 LLM 抽取，
并在「重新认识」或删除角色时支持精确取消尚未刷盘的缓冲任务。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import UUID

from src.config import settings

if TYPE_CHECKING:
    from src.memory.person_memory_service import PersonMemoryService

# 会话轮次防抖缓冲：按 (character_id, user_id) 合并短时间连发的多轮消息，降低重复 LLM 抽取与写竞争
_debounce_buffers: dict[tuple[UUID, str], list[tuple[str, str, UUID | None]]] = {}
_debounce_tasks: dict[tuple[UUID, str], asyncio.Task[Any]] = {}
# 缓冲硬上限：连发达到轮数或字符上限时立即刷盘，防止高频连续聊天饿死抽取并触发 [-800:] 截断丢事实
_MAX_DEBOUNCE_TURNS = 8
_MAX_DEBOUNCE_USER_CHARS = 700


def cancel_pending_person_memory_debounce(character_id: UUID, user_id: str) -> bool:
    """取消并清空指定 (character_id, user_id) 尚未落盘的防抖缓冲，防重置记忆后旧对话延迟回写复活。"""
    key = (character_id, user_id)
    had_pending = bool(_debounce_buffers.pop(key, None))
    prev_task = _debounce_tasks.pop(key, None)
    if prev_task is not None and not prev_task.done():
        prev_task.cancel()
        had_pending = True
    return had_pending


def cancel_character_person_memory_debounces(character_id: UUID) -> int:
    """删除角色时清空该角色名下所有尚未刷盘的防抖缓冲，避免 2 秒后触发孤立外键写入告警。"""
    target_keys = [k for k in set(_debounce_buffers) | set(_debounce_tasks) if k[0] == character_id]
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
    """按配置窗口防抖合并同一用户的连续对话后统一抽取 Person Memory（0 秒时退化为立即异步执行）。"""
    from src.core.background import spawn_background

    delay = settings.person_memory_debounce_seconds if debounce_seconds is None else debounce_seconds
    if delay <= 0:
        return spawn_background(
            service.update_memory(
                character_id=character_id,
                character_name=character_name,
                user_id=user_id,
                platform=platform,
                user_message=user_message,
                character_reply=character_reply,
                source_message_id=source_message_id,
            ),
            name=f"person_memory_update:{character_id}",
        )

    key = (character_id, user_id)
    buf = _debounce_buffers.setdefault(key, [])
    buf.append((user_message, character_reply, source_message_id))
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
            turns = _debounce_buffers.pop(key, [])
            if _debounce_tasks.get(key) is current:
                _debounce_tasks.pop(key, None)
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
            if _debounce_tasks.get(key) is current:
                _debounce_tasks.pop(key, None)

    task = spawn_background(_flush_after_delay(), name=f"person_memory_debounce:{character_id}:{user_id}")
    _debounce_tasks[key] = task
    return task
