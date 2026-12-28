"""零配置演示模式自动种子导入脚本（幂等：仅当 characters 表为空时导入角色与初始世界羁绊）。

用法（docker-compose.demo.yml 启动时通过 AUTO_SEED_DEMO=1 自动调用）：
    cd packages/backend && python -m scripts.seed_demo
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from redis.asyncio import Redis
from sqlalchemy import func, select, text
from structlog import get_logger

from src.actions.world_pack import resolve_world_pack_paths
from src.config import settings
from src.core.clock import WORLD_TIMEZONE
from src.db.models import Character, CharacterDiary, CharacterStateHistory, MemoryEpisode, Relation
from src.db.session import db
from src.memory.admission import TrustLevel
from src.modules.character.importer import CharacterImporter

logger = get_logger(__name__)


async def seed_initial_lore(
    session: Any,
    characters_by_name: dict[str, Character],
    lore_path: Path | None = None,
) -> dict[str, int]:
    """从 World Pack 的 `seed_lore.yaml` 注入初始角色羁绊、昨日记忆与开篇日记。

    仅在首次空库初始化时调用，消除前 20 分钟的关系、记忆与日记冷启动空白期。
    """
    path = lore_path
    if path is None:
        try:
            candidate = resolve_world_pack_paths().root / "seed_lore.yaml"
            if candidate.is_file():
                path = candidate
        except FileNotFoundError:
            path = None

    if path is None or not path.is_file():
        return {"relations": 0, "memories": 0, "diaries": 0, "history_snapshots": 0}

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    now_utc = datetime.now(UTC)
    world_yesterday = (datetime.now(WORLD_TIMEZONE) - timedelta(days=1)).replace(
        hour=22, minute=0, second=0, microsecond=0
    )

    rel_count = 0
    seen_pairs: set[tuple[Any, Any]] = set()
    for item in raw.get("relations") or []:
        if not isinstance(item, dict):
            continue
        src_char = characters_by_name.get(str(item.get("from") or ""))
        dst_char = characters_by_name.get(str(item.get("to") or ""))
        if src_char is None or dst_char is None or src_char.id == dst_char.id:
            continue
        strength = max(0, min(100, int(item.get("strength", 50))))
        rel_type = str(item.get("relationship_type") or "friend")
        fallback_note = str(item.get("notes") or "").strip() or None
        note_ab = str(item.get("notes_ab") or "").strip() or fallback_note
        note_ba = str(item.get("notes_ba") or "").strip() or fallback_note

        if (src_char.id, dst_char.id) not in seen_pairs:
            session.add(
                Relation(
                    character_id=src_char.id,
                    target_id=dst_char.id,
                    strength=strength,
                    relationship_type=rel_type,
                    last_interaction_at=now_utc - timedelta(hours=12),
                    notes=note_ab,
                )
            )
            seen_pairs.add((src_char.id, dst_char.id))
            rel_count += 1

        # 双向关系支持：存在 notes_ba 或对称关系时自动补写反向有向边，避免图谱单向失衡
        if item.get("bidirectional", True) and (dst_char.id, src_char.id) not in seen_pairs:
            session.add(
                Relation(
                    character_id=dst_char.id,
                    target_id=src_char.id,
                    strength=strength,
                    relationship_type=rel_type,
                    last_interaction_at=now_utc - timedelta(hours=12),
                    notes=note_ba,
                )
            )
            seen_pairs.add((dst_char.id, src_char.id))
            rel_count += 1

    mem_count = 0
    for item in raw.get("memories") or []:
        if not isinstance(item, dict):
            continue
        owner = characters_by_name.get(str(item.get("character") or ""))
        content = str(item.get("content") or "").strip()
        if owner is None or not content:
            continue
        hours_ago = max(1, int(item.get("hours_ago", 12)))
        related_ids = [
            rel_char.id
            for rel_name in (item.get("related") or [])
            if (rel_char := characters_by_name.get(str(rel_name))) is not None and rel_char.id != owner.id
        ]
        event_ts = now_utc - timedelta(hours=hours_ago)
        session.add(
            MemoryEpisode(
                character_id=owner.id,
                content=content,
                embedding=None,
                materialized=False,
                importance=max(1, min(10, int(item.get("importance", 6)))),
                timestamp=event_ts,
                event_time=event_ts,
                created_at=now_utc,
                action_id="seed_lore",
                location=str(item.get("location") or "plaza"),
                related_characters=related_ids,
                source_type="action",
                trust_level=TrustLevel.AGENT_OBSERVED.value,
            )
        )
        mem_count += 1

    diary_count = 0
    for item in raw.get("diaries") or []:
        if not isinstance(item, dict):
            continue
        owner = characters_by_name.get(str(item.get("character") or ""))
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or "").strip()
        if owner is None or not title or not content:
            continue
        session.add(
            CharacterDiary(
                character_id=owner.id,
                period="day",
                diary_date=world_yesterday,
                title=title,
                content=content,
                mood=str(item.get("mood") or "calm"),
            )
        )
        diary_count += 1

    history_count = 0
    for snap in raw.get("history_snapshots") or []:
        if not isinstance(snap, dict):
            continue
        offset_minutes = int(snap.get("offset_minutes", -30))
        recorded_at = now_utc + timedelta(minutes=offset_minutes)
        for entry in snap.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            owner = characters_by_name.get(str(entry.get("character") or ""))
            if owner is None:
                continue
            session.add(
                CharacterStateHistory(
                    character_id=owner.id,
                    location=str(entry.get("location") or "plaza"),
                    stamina=max(0, min(100, int(entry.get("stamina", 80)))),
                    satiety=max(0, min(100, int(entry.get("satiety", 70)))),
                    mood=str(entry.get("mood") or "calm"),
                    money=max(0, int(entry.get("money", 500))),
                    phone_battery=max(0, min(100, int(entry.get("phone_battery", 80)))),
                    social_energy=max(0, min(100, int(entry.get("social_energy", 65)))),
                    action_id=str(entry.get("action_id") or "relax"),
                    recorded_at=recorded_at,
                )
            )
            history_count += 1

    if rel_count or mem_count or diary_count or history_count:
        await session.flush()
    return {
        "relations": rel_count,
        "memories": mem_count,
        "diaries": diary_count,
        "history_snapshots": history_count,
    }


# 事务级咨询锁 ID：多副本同时启用 AUTO_SEED_DEMO=1 启动时串行化空库灌种，防止重复导入
_SEED_DEMO_ADVISORY_LOCK_ID = 718_293_105


async def seed_demo_characters(max_characters: int = 12) -> int:
    """当数据库暂无角色时，从当前 World Pack 导入示例角色卡并灌入初始世界羁绊（带事务咨询锁防并发重复灌种）。"""
    chars_dir = resolve_world_pack_paths().characters_dir
    if not chars_dir.is_dir():
        logger.warning("demo_seed_characters_dir_missing", path=str(chars_dir))
        return 0

    yaml_files = (sorted(chars_dir.glob("*.yaml")) + sorted(chars_dir.glob("*.yml")))[: max(1, max_characters)]
    if not yaml_files:
        return 0

    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    imported_chars: dict[str, Character] = {}
    try:
        async with db.session() as session:
            # 事务级咨询锁 + 锁内复查 COUNT(*)，确保多副本并发冷启动时严格仅执行一次种子导入
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_id)"),
                {"lock_id": _SEED_DEMO_ADVISORY_LOCK_ID},
            )
            existing = int((await session.execute(select(func.count()).select_from(Character))).scalar_one() or 0)
            if existing > 0:
                logger.info("demo_seed_skipped_existing", existing=existing)
                return 0

            importer = CharacterImporter(session, redis)
            for path in yaml_files:
                try:
                    # 独立 SAVEPOINT 隔离单张角色卡失败，避免单次 DB 约束异常污染整批种子事务
                    if hasattr(session, "begin_nested"):
                        async with session.begin_nested():
                            char = await importer.import_from_file(path)
                    else:
                        char = await importer.import_from_file(path)
                    imported_chars[char.name] = char
                except Exception as exc:
                    logger.warning("demo_seed_file_failed", file=path.name, error=str(exc))

            lore_stats = await seed_initial_lore(session, imported_chars)
            logger.info("demo_seed_lore_completed", **lore_stats)
    finally:
        await redis.close()
        await db.engine.dispose()

    logger.info("demo_seed_completed", imported=len(imported_chars))
    return len(imported_chars)


def main() -> None:
    count = asyncio.run(seed_demo_characters())
    print(f"[seed_demo] imported {count} characters")


if __name__ == "__main__":
    main()
