"""PG → Redis 单向状态缓存对账与场景占用自愈。

PostgreSQL (`character_states`) 是角色状态的单一事实真相源，Redis (`char:{id}:state`)
仅承担低延迟热缓存职责。当缓存键缺失或字段漂移时，本模块严格以 PG 权威行单向刷新
Redis（`pg_to_redis`），绝不反向用陈旧缓存覆写 PostgreSQL。
"""

from __future__ import annotations

from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from structlog import get_logger

from src.core.locks import (
    SHORT_CRITICAL_SECTION_TTL,
    TICK_LOCK_PREFIX,
    fenced_state_delete,
    fenced_state_write,
    release_lock,
    try_acquire_lock,
)
from src.core.rehydration import character_state_mapping
from src.core.state_codec import decode_state_value, encode_state_mapping
from src.db.models import Character, CharacterState

logger = get_logger(__name__)

# 参与对账的字段（与 tick 双写、PG 镜像列一一对应）
_RECONCILE_FIELDS = (
    "location",
    "stamina",
    "satiety",
    "mood",
    "mood_valence",
    "mood_arousal",
    "money",
    "phone_battery",
    "social_energy",
    "inventory",
    "current_action",
)

# 数值字段集合（PG int 列；Redis 侧经 decode_state_value 已还原为 int）
_INT_FIELDS = frozenset({"stamina", "satiety", "money", "phone_battery", "social_energy"})

# 浮点字段集合（PG float 列；连续二维情绪向量，带浮点精度容差）
_FLOAT_FIELDS = frozenset({"mood_valence", "mood_arousal"})

# 复合字段集合（PG JSONB 列；dict 语义比较）
_JSON_FIELDS = frozenset({"inventory", "current_action"})

# 写缓存失败时的优先修复队列：SADD 幂等，每轮对账先排空
_PRIORITIZE_KEY = "reconcile:prioritize"


async def request_character_repair(redis: Redis, character_id: Any) -> None:
    """把角色加入优先修复队列（tick 写 Redis 失败时调用）

    队列消费后角色立即进入本轮对账，无需等待最长一个全量周期；
    Redis 本身不可用时入队失败——此时全量扫描路径会照常兜底。
    """
    try:
        await redis.sadd(_PRIORITIZE_KEY, str(character_id))
    except Exception as e:
        logger.warning("reconcile_prioritize_enqueue_failed", error=str(e))


def fields_differ(field: str, redis_value: Any, pg_value: Any) -> bool:
    """比较单字段在两库的值是否实质不同"""
    if field in _INT_FIELDS:
        try:
            return int(redis_value) != int(pg_value or 0)
        except (TypeError, ValueError):
            return True
    if field in _FLOAT_FIELDS:
        try:
            default_val = 0.0 if field == "mood_valence" else 0.35
            pg_float = default_val if pg_value is None else float(pg_value)
            return abs(float(redis_value) - pg_float) > 1e-3
        except (TypeError, ValueError):
            return True
    if field in _JSON_FIELDS:
        if not isinstance(redis_value, dict) and redis_value is not None:
            return True
        if not isinstance(pg_value, dict) and pg_value is not None:
            return True
        return dict(redis_value or {}) != dict(pg_value or {})
    # location / mood：字符串比较（空值归一为 None）
    return (str(redis_value) if redis_value else None) != (str(pg_value) if pg_value else None)


def _has_non_empty_pg_value(field: str, pg_value: Any) -> bool:
    """判断 PG 权威字段是否携带有效非空值（None、空 dict、空字符串不要求 Redis 必须落键）。"""
    if pg_value is None:
        return False
    if field in _JSON_FIELDS:
        return bool(pg_value)
    if field in _INT_FIELDS or field in _FLOAT_FIELDS:
        return True
    return bool(str(pg_value).strip())


def collect_drift(pg_state: CharacterState, redis_hash: dict[Any, Any]) -> list[str]:
    """找出 Redis 哈希与 PG 权威行之间漂移或缺失的字段名列表（兼容 bytes 与 str 键）。"""
    normalized_hash: dict[str, Any] = {
        (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): v for k, v in (redis_hash or {}).items()
    }
    drift: list[str] = []
    for field in _RECONCILE_FIELDS:
        pg_value = getattr(pg_state, field, None)
        raw = normalized_hash.get(field)
        if raw is None or raw == "" or raw == b"":
            # Redis 缺失该字段但 PG 携带有效非空值时判为漂移，防止残缺缓存长期不自愈
            if _has_non_empty_pg_value(field, pg_value):
                drift.append(field)
            continue
        redis_value = decode_state_value(field, raw)
        if fields_differ(field, redis_value, pg_value):
            drift.append(field)
    return drift


SessionFactory = Any  # () -> AbstractAsyncContextManager[AsyncSession]


def _expected_occupancy(rows: list[tuple[Character, CharacterState]]) -> dict[str, int]:
    """从 (Character, CharacterState) 行集推导各场景期望在场人数（仅统计活跃角色，与地图口径一致）。"""
    counts: dict[str, int] = {}
    for character, pg_state in rows:
        if getattr(character, "is_active", True) is False:
            continue
        loc = pg_state.location
        if loc:
            counts[loc] = counts.get(loc, 0) + 1
    return counts


async def _reconcile_scene_visitors(redis: Redis, rows: list[tuple[Character, CharacterState]]) -> int:
    """按活跃角色 PG location 单向校准 `world:scene:visitors`、`current_count` 与 `scene:{id}:characters`。"""
    from src.modules.town.loader import SceneLoader
    from src.observability.metrics import RECONCILE_DRIFT_TOTAL, RECONCILE_REPAIR_TOTAL

    expected = _expected_occupancy(rows)
    expected_members: dict[str, set[str]] = {}
    for character, pg_state in rows:
        if getattr(character, "is_active", True) is False:
            continue
        if pg_state.location:
            expected_members.setdefault(pg_state.location, set()).add(str(character.id))

    raw = await redis.hgetall(SceneLoader.VISITORS_KEY)
    actual: dict[str, int] = {}
    for scene_id, count_raw in raw.items():
        scene_str = scene_id.decode("utf-8") if isinstance(scene_id, bytes | bytearray) else str(scene_id)
        count_text = count_raw.decode("utf-8") if isinstance(count_raw, bytes | bytearray) else str(count_raw)
        try:
            actual[scene_str] = int(count_text.strip().strip('"'))
        except (TypeError, ValueError):
            actual[scene_str] = -1

    drifted = {sid: cnt for sid, cnt in expected.items() if actual.get(sid, 0) != cnt}
    stale = [sid for sid in actual if sid not in expected and actual[sid] != 0]

    # 批量 pipeline 检查全部已注册及活跃场景成员 Set 是否与 PG 一致（含 visitors 已归零但成员 Set 残留的僵尸场景）
    from src.runtime import get_scene_loader

    scene_loader = get_scene_loader()
    known_scenes = set(scene_loader.get_all_scenes().keys()) if scene_loader is not None else set()
    member_drifted: set[str] = set()
    actual_members_by_scene: dict[str, set[str]] = {}
    check_scenes = sorted(set(expected_members) | set(actual) | known_scenes)
    if check_scenes:
        if hasattr(redis, "pipeline"):
            read_pipe = redis.pipeline(transaction=False)
            for sid in check_scenes:
                read_pipe.smembers(SceneLoader.SCENE_CHARACTERS_KEY.format(scene_id=sid))
            member_batches = await read_pipe.execute()
        else:
            member_batches = [
                await redis.smembers(SceneLoader.SCENE_CHARACTERS_KEY.format(scene_id=sid)) for sid in check_scenes
            ]
        for sid, raw_members in zip(check_scenes, member_batches, strict=True):
            actual_set = {
                m.decode("utf-8") if isinstance(m, bytes | bytearray) else str(m) for m in (raw_members or ())
            }
            actual_members_by_scene[sid] = actual_set
            if actual_set != expected_members.get(sid, set()):
                member_drifted.add(sid)

    all_dirty = set(drifted) | set(stale) | member_drifted
    if not all_dirty:
        return 0

    # 使用 MULTI/EXEC 原子事务并按集合差集增量 SADD/SREM，避免并发 Tick 感知在清空重写间隙读到空场景
    pipe = redis.pipeline(transaction=True)
    for sid in sorted(all_dirty):
        target = expected.get(sid, 0)
        state_key = SceneLoader.SCENE_STATE_KEY.format(scene_id=sid)
        chars_key = SceneLoader.SCENE_CHARACTERS_KEY.format(scene_id=sid)
        if target:
            pipe.hset(SceneLoader.VISITORS_KEY, sid, str(target))
        else:
            pipe.hdel(SceneLoader.VISITORS_KEY, sid)
        pipe.hset(state_key, "current_count", str(target))

        expected_set = expected_members.get(sid, set())
        actual_set = actual_members_by_scene.get(sid, set())
        if not expected_set:
            if actual_set:
                pipe.delete(chars_key)
        else:
            to_remove = sorted(actual_set - expected_set)
            to_add = sorted(expected_set - actual_set)
            if to_remove:
                pipe.srem(chars_key, *to_remove)
            if to_add:
                pipe.sadd(chars_key, *to_add)
    await pipe.execute()

    RECONCILE_DRIFT_TOTAL.labels(kind="scene_visitors").inc()
    RECONCILE_REPAIR_TOTAL.labels(direction="pg_to_redis").inc()
    logger.warning("reconcile_scene_visitors_repaired", scenes=sorted(all_dirty))
    return len(all_dirty)


async def run_reconciliation(redis: Redis, session_factory: SessionFactory) -> dict[str, int]:
    """执行一轮 PG → Redis 单向缓存对账，返回统计计数。

    修复方向统一为 `pg_to_redis`：
    - Redis 键缺失 → 从 PG 整键回灌
    - 字段值漂移 → 持有角色 Tick 锁并复核 PG version 后经 fencing CAS 刷新 Redis
    - 场景占用漂移 → 以 PG location 重算并同步修复 visitors 与 current_count
    """
    from src.observability.metrics import RECONCILE_DRIFT_TOTAL, RECONCILE_REPAIR_TOTAL

    stats = {"missing_keys": 0, "value_drift": 0, "repairs": 0}

    # 阶段一（短会话）：读取权威快照后立即归还 PG 连接，避免持事务等待全量 Redis RTT
    async with session_factory() as session:
        rows = (await session.execute(select(Character, CharacterState).join(CharacterState))).unique().all()

    by_id = {character.id: (character, pg_state) for character, pg_state in rows}

    prioritized: list[str] = []
    try:
        popped = await redis.spop(_PRIORITIZE_KEY, 100)
        if isinstance(popped, list | tuple | set):
            for cid_raw in popped:
                prioritized.append(cid_raw.decode("utf-8") if isinstance(cid_raw, bytes | bytearray) else str(cid_raw))
        elif popped is not None:
            prioritized.append(popped.decode("utf-8") if isinstance(popped, bytes | bytearray) else str(popped))
    except TypeError:
        for _ in range(100):
            single_raw: Any = await redis.spop(_PRIORITIZE_KEY)
            if single_raw is None:
                break
            prioritized.append(
                single_raw.decode("utf-8") if isinstance(single_raw, bytes | bytearray) else str(single_raw)
            )
    prioritized_ids: set[Any] = set()

    ordered: list[tuple[Character, CharacterState]] = []
    seen: set[Any] = set()
    for cid_str in prioritized:
        try:
            from uuid import UUID

            cid = UUID(cid_str)
        except ValueError:
            continue
        pair = by_id.get(cid)
        if pair is not None and cid not in seen:
            ordered.append(pair)
            seen.add(cid)
            prioritized_ids.add(cid)
    for character, pg_state in rows:
        if character.id not in seen:
            ordered.append((character, pg_state))
            seen.add(character.id)

    # 阶段二（事务外单次 pipeline）：批量拉取全部角色热缓存（N RTT -> 1 RTT）
    redis_snapshots: list[tuple[Any, dict[Any, Any]]] = []
    if ordered:
        if hasattr(redis, "pipeline"):
            read_pipe = redis.pipeline(transaction=False)
            for character, _pg_state in ordered:
                key = f"char:{character.id}:state"
                read_pipe.exists(key)
                read_pipe.hgetall(key)
            raw_batch = await read_pipe.execute()
            for idx in range(len(ordered)):
                redis_snapshots.append((raw_batch[idx * 2], raw_batch[idx * 2 + 1] or {}))
        else:
            for character, _pg_state in ordered:
                key = f"char:{character.id}:state"
                redis_snapshots.append((await redis.exists(key), await redis.hgetall(key) or {}))

    # 阶段三：逐个核验整键缺失与字段漂移，两种路径统一持 Tick 锁 + 复核 PG version + fencing CAS 写回
    for (character, pg_state), (exists, raw_hash) in zip(ordered, redis_snapshots, strict=True):
        key = f"char:{character.id}:state"
        is_missing = not exists
        drift = [] if is_missing else collect_drift(pg_state, raw_hash)
        if not is_missing and not drift:
            continue

        tick_lock_key = f"{TICK_LOCK_PREFIX}{character.id}"
        repair_token = await try_acquire_lock(redis, tick_lock_key, SHORT_CRITICAL_SECTION_TTL)
        if repair_token is None:
            logger.info("reconcile_repair_skipped_tick_active", character_id=str(character.id), missing=is_missing)
            if character.id in prioritized_ids:
                await request_character_repair(redis, character.id)
            continue
        try:
            if is_missing and await redis.exists(key):
                logger.debug("reconcile_missing_key_already_populated", character_id=str(character.id))
                continue

            async with session_factory() as verify_session:
                fresh_version = await verify_session.scalar(
                    select(CharacterState.version).where(CharacterState.character_id == character.id)
                )
            if fresh_version is None or int(fresh_version) != int(pg_state.version):
                logger.debug("reconcile_skip_stale_snapshot", character_id=str(character.id), missing=is_missing)
                continue

            if is_missing:
                written = await fenced_state_write(
                    redis,
                    tick_lock_key,
                    repair_token,
                    key,
                    character_state_mapping(pg_state),
                )
            else:
                non_null_fields = {f: getattr(pg_state, f) for f in drift if getattr(pg_state, f) is not None}
                null_fields = [f for f in drift if getattr(pg_state, f) is None]

                written = True
                if non_null_fields:
                    written = await fenced_state_write(
                        redis,
                        tick_lock_key,
                        repair_token,
                        key,
                        encode_state_mapping(non_null_fields),
                    )
                if written and null_fields:
                    written = await fenced_state_delete(
                        redis,
                        tick_lock_key,
                        repair_token,
                        key,
                        null_fields,
                    )
            if not written:
                logger.warning("reconcile_repair_fenced_rejected", character_id=str(character.id), missing=is_missing)
                if character.id in prioritized_ids:
                    await request_character_repair(redis, character.id)
                continue
        finally:
            try:
                await release_lock(redis, tick_lock_key, repair_token)
            except Exception as exc:
                logger.warning("reconcile_repair_lock_release_failed", character_id=str(character.id), error=str(exc))

        if is_missing:
            stats["missing_keys"] += 1
            stats["repairs"] += 1
            RECONCILE_DRIFT_TOTAL.labels(kind="missing_key").inc()
            RECONCILE_REPAIR_TOTAL.labels(direction="pg_to_redis").inc()
            logger.warning(
                "reconcile_missing_key_rehydrated",
                character_id=str(character.id),
                pg_version=int(pg_state.version),
            )
            continue

        stats["value_drift"] += 1
        stats["repairs"] += 1
        RECONCILE_DRIFT_TOTAL.labels(kind="value_drift").inc()
        RECONCILE_REPAIR_TOTAL.labels(direction="pg_to_redis").inc()
        logger.warning(
            "reconcile_drift_detected",
            character_id=str(character.id),
            fields=drift,
            direction="pg_to_redis",
            pg_version=int(pg_state.version),
        )

    stats["scene_visitors_repairs"] = await _reconcile_scene_visitors(redis, rows)

    if stats["repairs"]:
        logger.info("reconciliation_completed_with_repairs", **stats)
    else:
        logger.info("reconciliation_completed_clean", scanned=len(rows))
    return stats
