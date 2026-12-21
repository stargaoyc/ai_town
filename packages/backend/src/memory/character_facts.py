"""角色世界/邻里双时态语义事实账本（Character Semantic Facts Ledger）。

区分两类记忆：
- 情景记忆（MemoryEpisode）：append-only，记录“某时某地发生了什么”，永不变假；
- 语义事实（CharacterFact）：记录“某人/某地点当前的客观状态”（如“咖啡店正在举办抹茶限定”或“春树在拍校报专题”），
  按 `subject_key` 实现双时态覆写（旧事实标记 `invalidated_at` 并保留审计链，检索默认仅返回当前有效事实），
  避免长期运行后旧环境认知与新状态并存引发幻觉。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from structlog import get_logger

from src.memory.admission import TrustLevel, admit_memory_text

logger = get_logger(__name__)

_FACTS_KEY_PREFIX = "char:facts:"
_MAX_FACTS_PER_CHARACTER = 40


@dataclass(frozen=True)
class CharacterFact:
    """单条双时态世界/邻里语义事实。"""

    id: str
    subject_key: str
    content: str
    valid_from: str
    invalidated_at: str | None = None
    superseded_by: str | None = None
    trust_level: str = TrustLevel.AGENT_OBSERVED.value


def _facts_key(character_id: UUID | str) -> str:
    return f"{_FACTS_KEY_PREFIX}{character_id}"


def _normalize_subject_key(subject_key: str) -> str:
    return " ".join((subject_key or "").strip().lower().split())[:64]


class CharacterFactLedger:
    """基于 Redis Hash 的轻量双时态语义事实账本（零额外表迁移、按 subject_key 自动取代旧事实）。"""

    def __init__(self, redis: Any | None) -> None:
        self.redis = redis

    async def upsert_fact(
        self,
        character_id: UUID | str,
        *,
        subject_key: str,
        content: str,
        trust_level: str = TrustLevel.AGENT_OBSERVED.value,
        valid_from: datetime | None = None,
    ) -> CharacterFact | None:
        """写入最新语义事实，并将同 subject_key 的历史有效事实时态失效。"""
        if self.redis is None or not hasattr(self.redis, "hgetall"):
            return None

        norm_key = _normalize_subject_key(subject_key)
        if not norm_key:
            return None

        admitted, cleaned, _reason = admit_memory_text(content, trust_level=trust_level)
        if not admitted or not cleaned:
            return None

        now_iso = (valid_from or datetime.now(UTC)).isoformat()
        new_id = uuid4().hex[:12]
        new_fact = CharacterFact(
            id=new_id,
            subject_key=norm_key,
            content=cleaned[:200],
            valid_from=now_iso,
            invalidated_at=None,
            superseded_by=None,
            trust_level=trust_level,
        )

        key = _facts_key(character_id)
        try:
            raw_map = await self.redis.hgetall(key)
        except Exception as exc:
            logger.debug("character_facts_read_failed", character_id=str(character_id), error=str(exc))
            return None

        updates: dict[str, str] = {new_id: json.dumps(asdict(new_fact), ensure_ascii=False)}
        all_items: list[tuple[str, dict[str, Any]]] = [(new_id, asdict(new_fact))]
        for fid, raw in (raw_map or {}).items():
            fid_str = fid.decode("utf-8") if isinstance(fid, bytes | bytearray) else str(fid)
            try:
                raw_text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
                obj = json.loads(raw_text)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("subject_key") == norm_key and obj.get("invalidated_at") is None:
                if str(obj.get("content") or "") == new_fact.content:
                    # 相同内容幂等返回，不产生冗余历史版本
                    return CharacterFact(
                        id=str(obj.get("id") or fid_str),
                        subject_key=str(obj.get("subject_key") or norm_key),
                        content=str(obj.get("content") or new_fact.content),
                        valid_from=str(obj.get("valid_from") or now_iso),
                        invalidated_at=str(obj["invalidated_at"]) if obj.get("invalidated_at") is not None else None,
                        superseded_by=str(obj["superseded_by"]) if obj.get("superseded_by") is not None else None,
                        trust_level=str(obj.get("trust_level") or trust_level),
                    )
                obj["invalidated_at"] = now_iso
                obj["superseded_by"] = new_id
                updates[fid_str] = json.dumps(obj, ensure_ascii=False)
            all_items.append((fid_str, obj))

        try:
            await self.redis.hset(key, mapping=updates)
            # 控制账本规模：超出上限时优先淘汰最早失效的历史版本
            if len(all_items) > _MAX_FACTS_PER_CHARACTER and hasattr(self.redis, "hdel"):
                invalidated = sorted(
                    (
                        (fid, str(obj.get("invalidated_at") or ""))
                        for fid, obj in all_items
                        if obj.get("invalidated_at") is not None
                    ),
                    key=lambda pair: pair[1],
                )
                overflow = len(all_items) - _MAX_FACTS_PER_CHARACTER
                to_drop = [fid for fid, _ts in invalidated[:overflow]]
                if to_drop:
                    await self.redis.hdel(key, *to_drop)
        except Exception as exc:
            logger.debug("character_facts_write_failed", character_id=str(character_id), error=str(exc))
            return None
        return new_fact

    async def list_active_facts(self, character_id: UUID | str, *, limit: int = 8) -> list[CharacterFact]:
        """仅返回当前仍有效（invalidated_at is None）的语义事实，按生效时间倒序。"""
        if self.redis is None or not hasattr(self.redis, "hgetall"):
            return []
        try:
            raw_map = await self.redis.hgetall(_facts_key(character_id))
        except Exception:
            return []

        active: list[CharacterFact] = []
        for raw in (raw_map or {}).values():
            try:
                raw_text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
                obj = json.loads(raw_text)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(obj, dict) or obj.get("invalidated_at") is not None:
                continue
            if not obj.get("id") or not obj.get("content"):
                continue
            active.append(
                CharacterFact(
                    id=str(obj["id"]),
                    subject_key=str(obj.get("subject_key") or ""),
                    content=str(obj["content"]),
                    valid_from=str(obj.get("valid_from") or ""),
                    invalidated_at=None,
                    superseded_by=None,
                    trust_level=str(obj.get("trust_level") or TrustLevel.AGENT_OBSERVED.value),
                )
            )
        active.sort(key=lambda f: f.valid_from, reverse=True)
        return active[: max(1, limit)]

    async def format_for_prompt(self, character_id: UUID | str, *, limit: int = 5) -> str:
        """渲染当前有效语义事实为紧凑列表，供决策 Prompt 注入。"""
        facts = await self.list_active_facts(character_id, limit=limit)
        if not facts:
            return ""
        return "\n".join(f"- [当前已知事实] {f.content}" for f in facts)
