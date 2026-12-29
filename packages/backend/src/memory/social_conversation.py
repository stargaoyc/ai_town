"""社交会话服务：O(1) 索引 + 事件驱动的角色间对话状态机。

会话生命周期：
  pending（A 发起）-> active（首轮发言后）-> ended（硬上限 / 软结束 / 超时）

Redis 索引结构（零 SCAN）：
- ``social:conv:{conv_id}`` (Hash): 会话元数据与有序台词 transcript
- ``social:conv:pair:{min_id}:{max_id}`` (String): 双向角色对 -> 活跃 conv_id（O(1) 复用）
- ``social:conv:char:{character_id}`` (Set): 角色参与的活跃 conv_id 集合（O(1) 待回复查询）
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from uuid import uuid4

from structlog import get_logger

from src.config import settings
from src.runtime import get_redis

logger = get_logger(__name__)

_CONV_PREFIX = "social:conv:"
_PAIR_INDEX_PREFIX = "social:conv:pair:"
_CHAR_INDEX_PREFIX = "social:conv:char:"
_CONV_TTL = 180
_TRANSCRIPT_MAX_LINES = 20

_END_SIGNALS = frozenset({"不想聊了", "不说了", "先这样吧", "下次再说", "拜拜", "再见", "我先走了", "困了", "睡了"})


def _pair_key(char_a: str, char_b: str) -> str:
    low, high = sorted((char_a, char_b))
    return f"{_PAIR_INDEX_PREFIX}{low}:{high}"


def _char_index_key(character_id: str) -> str:
    return f"{_CHAR_INDEX_PREFIX}{character_id}"


@dataclass
class SocialConversation:
    """角色间社交会话实体"""

    id: str
    char_a: str
    char_b: str
    scene: str
    status: str  # pending / active / ended
    topic: str
    turn_count: int
    last_turn_at: float
    last_speaker: str = ""
    ended_reason: str | None = None
    transcript: list[str] = field(default_factory=list)

    @classmethod
    def new(cls, char_a: str, char_b: str, scene: str, topic: str = "") -> SocialConversation:
        return cls(
            id=uuid4().hex[:16],
            char_a=char_a,
            char_b=char_b,
            scene=scene,
            status="pending",
            topic=topic,
            turn_count=0,
            last_turn_at=time.time(),
            last_speaker="",
            transcript=[],
        )

    @staticmethod
    def key(conv_id: str) -> str:
        return f"{_CONV_PREFIX}{conv_id}"

    def to_redis(self) -> dict[str, str]:
        return {
            "id": self.id,
            "char_a": self.char_a,
            "char_b": self.char_b,
            "scene": self.scene,
            "status": self.status,
            "topic": self.topic,
            "turn_count": str(self.turn_count),
            "last_turn_at": str(self.last_turn_at),
            "last_speaker": self.last_speaker,
            "ended_reason": self.ended_reason or "",
            "transcript": json.dumps(self.transcript, ensure_ascii=False),
        }

    @classmethod
    def from_redis(cls, data: dict[str, str]) -> SocialConversation:
        raw_transcript = data.get("transcript", "[]")
        transcript: list[str] = []
        if raw_transcript:
            try:
                parsed = json.loads(raw_transcript)
                if isinstance(parsed, list):
                    transcript = [str(item) for item in parsed]
            except (json.JSONDecodeError, TypeError):
                transcript = []
        try:
            turn_count = int(str(data.get("turn_count", "0") or "0").strip().strip('"'))
        except (TypeError, ValueError):
            turn_count = 0
        try:
            last_turn_at = float(str(data.get("last_turn_at", "0") or "0").strip().strip('"'))
        except (TypeError, ValueError):
            last_turn_at = 0.0
        return cls(
            id=data.get("id", ""),
            char_a=data.get("char_a", ""),
            char_b=data.get("char_b", ""),
            scene=data.get("scene", ""),
            status=data.get("status", "pending"),
            topic=data.get("topic", ""),
            turn_count=turn_count,
            last_turn_at=last_turn_at,
            last_speaker=data.get("last_speaker", ""),
            ended_reason=data.get("ended_reason") or None,
            transcript=transcript,
        )


def _conv_ttl() -> int:
    """动态会话 TTL：确保严格覆盖 chat_idle_ticks * world_tick_seconds 超时窗口，防未超时提前蒸发。"""
    idle_window = int(settings.world_tick_seconds * settings.chat_idle_ticks)
    return max(_CONV_TTL, idle_window + 60)


class SocialConversationService:
    """社交会话服务：O(1) 索引维护、台词持久化与三层终止判定。"""

    @property
    def max_turns(self) -> int:
        return settings.chat_max_turns

    async def create_or_get(self, char_a: str, char_b: str, scene: str, topic: str = "") -> SocialConversation:
        """O(1) 查找双方活跃会话，不存在或已结束时创建新会话。"""
        redis = get_redis()
        if redis is None:
            return SocialConversation.new(char_a, char_b, scene, topic)

        pkey = _pair_key(char_a, char_b)
        existing_id = await redis.get(pkey)
        if existing_id:
            conv_id = (
                (existing_id.decode("utf-8") if isinstance(existing_id, (bytes, bytearray)) else str(existing_id))
                .strip()
                .strip('"')
            )
            conv = await self.get(conv_id)
            if conv is not None and conv.status != "ended":
                conv.status = "active"
                await self._save(conv)
                return conv

        conv = SocialConversation.new(char_a, char_b, scene, topic)
        ttl = _conv_ttl()
        # 先按唯一 conv.id 写好会话本体 Hash，再原子抢占 pair_key（SET ... NX）：
        # 确保竞争失败方读取 winner_id 时胜出者的会话本体必已存在，消除先抢键后写本体导致败者覆盖 pair_key 的竞态
        conv_key = SocialConversation.key(conv.id)
        await redis.hset(conv_key, mapping=conv.to_redis())  # type: ignore[arg-type]
        await redis.expire(conv_key, ttl)
        try:
            claimed = await redis.set(pkey, conv.id, ex=ttl, nx=True)
        except TypeError:
            claimed = True
        if not claimed:
            winner_id = await redis.get(pkey)
            if winner_id:
                winner_str = (
                    (winner_id.decode("utf-8") if isinstance(winner_id, (bytes, bytearray)) else str(winner_id))
                    .strip()
                    .strip('"')
                )
                winner = await self.get(winner_str)
                if winner is not None and winner.status != "ended":
                    if hasattr(redis, "delete"):
                        await redis.delete(conv_key)
                    winner.status = "active"
                    await self._save(winner)
                    return winner
        await self._save(conv)
        return conv

    async def get(self, conv_id: str) -> SocialConversation | None:
        redis = get_redis()
        if redis is None:
            return None
        data = await redis.hgetall(SocialConversation.key(conv_id))
        if not data:
            return None
        decoded = {
            (k.decode("utf-8") if isinstance(k, (bytes, bytearray)) else str(k)): (
                v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else str(v)
            )
            for k, v in data.items()
        }
        return SocialConversation.from_redis(decoded)

    async def pending_for(self, character_id: str) -> list[SocialConversation]:
        """O(1) 查询该角色待回复的活跃会话（仅对方最后发言且未超时）。"""
        redis = get_redis()
        if redis is None:
            return []

        idx_key = _char_index_key(character_id)
        member_ids = await redis.smembers(idx_key)
        if not member_ids:
            return []

        ordered_ids = [
            raw_id.decode("utf-8") if isinstance(raw_id, (bytes, bytearray)) else str(raw_id) for raw_id in member_ids
        ]
        loaded_convs: list[tuple[str, SocialConversation | None]] = []
        if hasattr(redis, "pipeline"):
            pipe = redis.pipeline(transaction=False)
            for conv_id in ordered_ids:
                pipe.hgetall(SocialConversation.key(conv_id))
            raw_hashes = await pipe.execute()
            for conv_id, data in zip(ordered_ids, raw_hashes, strict=True):
                if not data:
                    loaded_convs.append((conv_id, None))
                else:
                    decoded = {
                        (k.decode("utf-8") if isinstance(k, (bytes, bytearray)) else str(k)): (
                            v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else str(v)
                        )
                        for k, v in data.items()
                    }
                    loaded_convs.append((conv_id, SocialConversation.from_redis(decoded)))
        else:
            for conv_id in ordered_ids:
                loaded_convs.append((conv_id, await self.get(conv_id)))

        result: list[SocialConversation] = []
        stale_ids: list[str] = []
        for conv_id, conv in loaded_convs:
            if conv is None or conv.status == "ended":
                stale_ids.append(conv_id)
                continue
            if await self.check_timeout(conv):
                stale_ids.append(conv_id)
                continue
            if conv.status == "active" and conv.last_speaker and conv.last_speaker != character_id:
                result.append(conv)

        if stale_ids:
            await redis.srem(idx_key, *stale_ids)
        return result

    async def _save(self, conv: SocialConversation) -> None:
        redis = get_redis()
        if redis is None:
            return
        pkey = _pair_key(conv.char_a, conv.char_b)
        idx_a = _char_index_key(conv.char_a)
        idx_b = _char_index_key(conv.char_b)
        conv_key = SocialConversation.key(conv.id)
        mapping = conv.to_redis()
        ttl = _conv_ttl()

        if hasattr(redis, "pipeline"):
            pipe = redis.pipeline(transaction=False)
            pipe.hset(conv_key, mapping=mapping)  # type: ignore[arg-type]
            pipe.expire(conv_key, ttl)
            if conv.status == "ended":
                pipe.delete(pkey)
                pipe.srem(idx_a, conv.id)
                pipe.srem(idx_b, conv.id)
            else:
                pipe.set(pkey, conv.id, ex=ttl)
                pipe.sadd(idx_a, conv.id)
                pipe.expire(idx_a, ttl)
                pipe.sadd(idx_b, conv.id)
                pipe.expire(idx_b, ttl)
            await pipe.execute()
            return

        await redis.hset(conv_key, mapping=mapping)  # type: ignore[arg-type]
        await redis.expire(conv_key, ttl)
        if conv.status == "ended":
            await redis.delete(pkey)
            await redis.srem(idx_a, conv.id)
            await redis.srem(idx_b, conv.id)
        else:
            await redis.set(pkey, conv.id, ex=ttl)
            await redis.sadd(idx_a, conv.id)
            await redis.expire(idx_a, ttl)
            await redis.sadd(idx_b, conv.id)
            await redis.expire(idx_b, ttl)

    async def advance_turn(
        self,
        conv: SocialConversation,
        speaker: str = "",
        line: str = "",
    ) -> tuple[SocialConversation, bool]:
        """推进一轮对话，将 pending 转为 active，记录发言方与台词并检查硬上限。"""
        conv.turn_count += 1
        conv.last_turn_at = time.time()
        if speaker:
            conv.last_speaker = speaker
        if line:
            for seg in line.splitlines():
                cleaned = seg.strip()
                if cleaned:
                    conv.transcript.append(cleaned)
            if len(conv.transcript) > _TRANSCRIPT_MAX_LINES:
                conv.transcript = conv.transcript[-_TRANSCRIPT_MAX_LINES:]
        if conv.status == "pending":
            conv.status = "active"
        if self._check_termination(conv):
            await self._end(conv, "hard_limit")
            return conv, True
        await self._save(conv)
        return conv, False

    async def end_with_reason(self, conv: SocialConversation, reason: str) -> None:
        await self._end(conv, reason)

    async def soft_end_if_intended(self, conv: SocialConversation, reply: str) -> bool:
        """检测回复中的结束意图，命中则终止会话。"""
        for signal in _END_SIGNALS:
            if signal in reply:
                await self._end(conv, "soft_end")
                return True
        return False

    async def check_timeout(self, conv: SocialConversation) -> bool:
        """超时检测：超过 chat_idle_ticks 个世界 Tick 无回应则终止。"""
        idle_limit = settings.world_tick_seconds * settings.chat_idle_ticks
        if time.time() - conv.last_turn_at > idle_limit:
            await self._end(conv, "timeout")
            return True
        return False

    def _check_termination(self, conv: SocialConversation) -> bool:
        return conv.turn_count >= settings.chat_max_turns

    async def _end(self, conv: SocialConversation, reason: str) -> None:
        conv.status = "ended"
        conv.ended_reason = reason
        await self._save(conv)
        logger.info("conversation_ended", conv_id=conv.id, reason=reason, turns=conv.turn_count)
