"""启动时 PG → Redis 热缓存预热与场景占用重建。

PostgreSQL 是角色与世界状态的单一事实真相源；Redis 重启或清空后，
启动时从 PG 权威表回灌缺失的热缓存键与场景在场索引。
"""

from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis
from structlog import get_logger

from src.core.clock import WORLD_TIMEZONE
from src.core.state_codec import encode_state_mapping
from src.db.models import CharacterState
from src.db.repositories import CharacterRepository, WorldSnapshotRepository
from src.db.session import db

logger = get_logger(__name__)


def character_state_mapping(st: CharacterState) -> dict[str, str]:
    """将 PG CharacterState 行编码为 Redis 哈希映射（回灌用）"""
    data: dict[str, object] = {
        "location": st.location,
        "stamina": st.stamina,
        "satiety": st.satiety,
        "mood": st.mood,
        "money": st.money,
        "inventory": st.inventory,
        "current_action": st.current_action,
        "phone_battery": st.phone_battery,
        "social_energy": st.social_energy,
    }
    valence = getattr(st, "mood_valence", None)
    arousal = getattr(st, "mood_arousal", None)
    if valence is not None:
        data["mood_valence"] = float(valence)
    if arousal is not None:
        data["mood_arousal"] = float(arousal)
    return encode_state_mapping(data)


async def restore_character_to_redis(redis: Redis, state: CharacterState) -> None:
    """把单个角色的 PG 镜像写回 Redis（键不存在才调用方判断后使用）"""
    await redis.hset(
        f"char:{state.character_id}:state",
        mapping=character_state_mapping(state),  # type: ignore[arg-type]
    )


async def rehydrate_states(redis: Redis) -> None:
    """扫描 PG 镜像，回灌 Redis 缺失的实时状态键

    1. character_states → char:{id}:state（键缺失才写）
    2. 最新 world_snapshots → world:state（键缺失才写）
    3. 场景占用全量重建（visitors/成员名单无其他恢复路径）
    """
    # 角色状态回灌：短会话读 PG 镜像与活跃子集后立即释放 DB 连接，再用单次 pipeline 批量检查缺失键（N RTT -> 1 RTT）
    restored_chars = 0
    async with db.session() as session:
        char_repo = CharacterRepository(session)
        states = await char_repo.get_all_states()
        try:
            active_states = await char_repo.get_all_states(active_only=True)
        except TypeError:
            active_states = states
    if states:
        exists_flags: list[Any]
        pipe = redis.pipeline(transaction=False) if hasattr(redis, "pipeline") else None
        if pipe is not None and hasattr(pipe, "exists"):
            for st in states:
                pipe.exists(f"char:{st.character_id}:state")
            exists_flags = list(await pipe.execute())
        else:
            exists_flags = [await redis.exists(f"char:{st.character_id}:state") for st in states]
        for st, exists in zip(states, exists_flags, strict=True):
            if exists:
                continue
            await restore_character_to_redis(redis, st)
            restored_chars += 1
    if restored_chars:
        logger.info("rehydrated_character_states", count=restored_chars)

    # 世界状态回灌（短会话读取最新快照后立即释放 DB 连接，再恢复 world:state 与 world:state:time）
    async with db.session() as session:
        snapshot_repo = WorldSnapshotRepository(session)
        snapshot = await snapshot_repo.get_latest()
    if snapshot is not None and not await redis.exists("world:state"):
        from src.config import settings
        from src.core.world.evolutions.time_evolution import TIME_KEY, compute_day_phase, compute_season

        local_wt: datetime | None = None
        if snapshot.world_time is not None:
            local_wt = (
                snapshot.world_time.astimezone(WORLD_TIMEZONE)
                if snapshot.world_time.tzinfo is not None
                else snapshot.world_time.replace(tzinfo=WORLD_TIMEZONE)
            )
        wt_iso = local_wt.isoformat() if local_wt is not None else ""
        clock_mode = (settings.world_clock_mode or "accelerated").strip().lower()
        clock_mult = (
            round(1.0 / 60.0, 6)
            if clock_mode == "realtime"
            else round(settings.world_tick_minutes / max(settings.world_tick_seconds, 1), 6)
        )
        mapping: dict[str, str] = {
            "tick_id": str(snapshot.tick_id),
            "world_time": wt_iso,
            "weather": snapshot.weather or "sunny",
            "clock_mode": clock_mode,
            "clock_multiplier": str(clock_mult),
            "updated_at": datetime.now(UTC).isoformat(),
        }
        if local_wt is not None:
            day_phase = compute_day_phase(local_wt.hour)
            season = compute_season(local_wt.month)
            mapping["day_phase"] = day_phase
            mapping["season"] = season
            if not await redis.exists(TIME_KEY):
                await redis.hset(
                    TIME_KEY,
                    mapping={
                        "world_time": wt_iso,
                        "tick_id": str(snapshot.tick_id),
                        "day_phase": day_phase,
                        "season": season,
                        "clock_mode": clock_mode,
                        "clock_multiplier": str(clock_mult),
                    },
                )
        await redis.hset("world:state", mapping=mapping)  # type: ignore[arg-type]
        logger.info("rehydrated_world_state", tick_id=snapshot.tick_id)

    await rebuild_scene_occupancy(redis, states=active_states)


async def rebuild_scene_occupancy(redis: Redis, *, states: list[CharacterState] | None = None) -> int:
    """从 PG 活跃角色的 location 全量重建场景占用三件套（含已清空场景归零，避免停用角色或残留幽灵人数）。

    world:scene:visitors / scene:{id}:characters / scene:{id}:state.current_count
    PG 的 location 是唯一可推导真相源；传入已加载的 states 时跳过重复查询 PG。
    """
    from src.modules.town.loader import SceneLoader
    from src.runtime import get_scene_loader

    if states is None:
        async with db.session() as session:
            char_repo = CharacterRepository(session)
            try:
                states = await char_repo.get_all_states(active_only=True)
            except TypeError:
                states = await char_repo.get_all_states()

    members: dict[str, list[str]] = {}
    for st in states:
        if st.location:
            members.setdefault(st.location, []).append(str(st.character_id))

    scene_loader = get_scene_loader()
    all_scene_ids = set(members.keys())
    try:
        prev_visitors = await redis.hgetall(SceneLoader.VISITORS_KEY)
        for k in prev_visitors or {}:
            all_scene_ids.add(k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k))
    except Exception as exc:
        logger.debug("rehydration_prev_visitors_read_failed", error=str(exc))
    if scene_loader is not None:
        all_scene_ids |= set(scene_loader.get_all_scenes().keys())

    # 使用 MULTI/EXEC 事务保证场景计数与成员集合原子切换，避免并发读取看到瞬时空场景
    pipe = redis.pipeline(transaction=True)
    pipe.delete(SceneLoader.VISITORS_KEY)
    for scene_id in sorted(all_scene_ids):
        ids = members.get(scene_id, [])
        chars_key = SceneLoader.SCENE_CHARACTERS_KEY.format(scene_id=scene_id)
        state_key = SceneLoader.SCENE_STATE_KEY.format(scene_id=scene_id)
        pipe.delete(chars_key)
        if ids:
            pipe.sadd(chars_key, *ids)
            pipe.hset(SceneLoader.VISITORS_KEY, scene_id, str(len(ids)))
        pipe.hset(state_key, "current_count", str(len(ids)))
    await pipe.execute()

    logger.info("scene_occupancy_rebuilt", characters=len(states), scenes=len(members))
    return len(states)
