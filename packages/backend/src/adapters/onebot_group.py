"""OneBot 群聊上下文环、入站限流与智能回复判定 Mixin（自 adapters/onebot.py 抽离）。

运行时辅助函数与数据库对象统一经 `src.adapters.onebot` 解析，保持单测 monkeypatch 100% 兼容。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import WebSocket
from structlog import get_logger

from src.messaging import MessageService

logger = get_logger(__name__)


class OneBotGroupMixin:
    """OneBot 群聊上下文环读写、入站限流与智能回复决策 Mixin。"""

    async def _check_inbound_rate_limit(self, chat_kind: str, chat_id: str | int | None) -> bool:
        """每会话入站固定窗口限流，返回 False 表示超限应静默丢弃。"""
        import src.adapters.onebot as onebot_mod

        limit = onebot_mod._get_rate_limit_per_minute()
        if limit <= 0 or chat_id is None:
            return True

        from src.runtime import get_redis
        from src.security.rate_limiter import RateLimiter

        redis_client = get_redis()
        if redis_client is None:
            return True
        limiter = RateLimiter(redis_client, key_prefix=f"onebot:rl:{chat_kind}")
        try:
            allowed = await limiter.check(
                str(chat_id),
                max_requests=limit,
                window_seconds=onebot_mod._RATE_LIMIT_WINDOW_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                "onebot_rate_limit_check_failed_open",
                chat_kind=chat_kind,
                chat_id=str(chat_id),
                error=str(exc),
            )
            return True
        if not allowed:
            logger.warning(
                "onebot_rate_limited",
                chat_kind=chat_kind,
                chat_id=str(chat_id),
                limit=limit,
                window_seconds=onebot_mod._RATE_LIMIT_WINDOW_SECONDS,
            )
        return allowed

    @staticmethod
    def _group_context_key(group_id: str) -> str:
        return f"onebot:group:{group_id}:recent"

    async def _record_group_message(self, redis: Any, group_id: str, sender: str, text: str) -> None:
        """群消息写入共享上下文环（单次 pipeline 合并 LPUSH+LTRIM+EXPIRE，3 RTT -> 1 RTT）。"""
        import src.adapters.onebot as onebot_mod

        entry = json.dumps({"sender": sender[:50], "text": text[:200]}, ensure_ascii=False)
        key = self._group_context_key(group_id)
        if hasattr(redis, "pipeline"):
            pipe = redis.pipeline(transaction=False)
            pipe.lpush(key, entry)
            pipe.ltrim(key, 0, onebot_mod._GROUP_CONTEXT_MAX_MESSAGES - 1)
            pipe.expire(key, onebot_mod._GROUP_CONTEXT_TTL_SECONDS)
            await pipe.execute()
            return
        await redis.lpush(key, entry)
        await redis.ltrim(key, 0, onebot_mod._GROUP_CONTEXT_MAX_MESSAGES - 1)
        await redis.expire(key, onebot_mod._GROUP_CONTEXT_TTL_SECONDS)

    async def _read_group_context(self, redis: Any, group_id: str) -> list[dict[str, str]]:
        """读取群共享上下文环（旧→新顺序）；坏行跳过。"""
        import src.adapters.onebot as onebot_mod

        raw_items = await redis.lrange(
            self._group_context_key(group_id),
            0,
            onebot_mod._GROUP_CONTEXT_MAX_MESSAGES - 1,
        )
        out: list[dict[str, str]] = []
        for item in reversed(raw_items):
            try:
                text = item.decode("utf-8") if isinstance(item, bytes | bytearray) else str(item)
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    out.append({"sender": str(parsed.get("sender", "")), "text": str(parsed.get("text", ""))})
            except Exception:
                continue
        return out

    async def _should_reply_in_group(
        self,
        message: str,
        sender_user_id: str | int | None,
        onebot_ws: WebSocket,
        group_id: str | int | None = None,
    ) -> tuple[bool, str]:
        """群聊智能回复决策 - 调用 MessageService.should_reply_in_group。"""
        del onebot_ws
        import src.adapters.onebot as onebot_mod

        llm_client, prompts_obj, redis_client = onebot_mod._get_llm_globals()
        if llm_client is None or prompts_obj is None:
            return False, "llm_not_ready"

        character_id = onebot_mod._resolve_character_id(is_group=True, group_id=group_id)
        if character_id is None:
            return False, "character_not_configured"

        try:
            async with onebot_mod.db.session() as session:
                from src.db.repositories import CharacterRepository

                char_repo = CharacterRepository(session)
                character = await char_repo.get_by_id(character_id)
                character_name = character.name if character is not None else ""
                if not character_name:
                    return False, "character_name_empty"

                assert llm_client is not None and prompts_obj is not None
                svc = MessageService(
                    session=session,
                    llm=llm_client,
                    prompts=prompts_obj,
                    redis=redis_client,
                )
                internal_user_id = f"qq_{sender_user_id}" if sender_user_id is not None else "qq_unknown"
                return await svc.should_reply_in_group(
                    character_id=character_id,
                    character_name=character_name,
                    message=message,
                    sender_user_id=internal_user_id,
                )
        except Exception as e:
            logger.error(
                "group_reply_decision_failed",
                character_id=str(character_id),
                error=str(e),
                exc_info=True,
            )
            return False, f"decision_error:{type(e).__name__}"
