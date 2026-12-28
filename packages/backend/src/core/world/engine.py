"""World Engine - 世界状态推进引擎

World Tick 主循环流程：
1. Redis 分布式锁选主（Leader Election）
2. 每 N 秒执行一次 Tick：
   - 调用所有 Evolution.evolve()
   - 合并世界状态变更
   - 持久化到 Redis world:state
   - 每 M Tick 持久化差分事件到 world_events（仅状态变化时写入）
   - 每 1000 Tick 持久化完整快照到 world_snapshots（冷启动恢复）
3. 锁续租 & 监控

设计要点：
- 单实例运行：通过 Redis 分布式锁确保只有一个实例在推进世界
- 容错性：锁 TTL 自动过期，避免死锁
- 可观测性：每次 Tick 记录日志，便于监控和调试
- 事件去重：仅在状态变化时写入 world_events，避免事件风暴
- 快照闭环：定期快照 + 增量事件，冷启动恢复时间恒定
"""

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis
from structlog import get_logger

from src.config import settings
from src.core.clock import parse_world_time
from src.core.locks import release_lock, renew_lock
from src.core.world.evolutions import default_evolutions
from src.db.models import WorldEvent, WorldSnapshot
from src.db.repositories import WorldEventRepository, WorldSnapshotRepository
from src.db.session import db as db
from src.observability.metrics import (
    REDIS_CONNECTED,
    WORLD_TICK_DURATION,
    WORLD_TICK_ERRORS,
    WORLD_TICK_ID,
    WORLD_TICK_TOTAL,
)
from src.observability.tracing import trace_span

logger = get_logger(__name__)

# fencing 原子写：仅当 world:state 的 fence 字段仍等于本 leader 的纪元时
# 才允许写入整份摘要映射。此前 check-then-act 只把双写窗口从「整个停顿时长」
# 收窄到「单次检查之后」；CAS 把校验与写入合并进单个 Redis 原子操作，
# 旧 leader 停顿苏醒后的任何写入都会被直接拒绝（返回 0）。
_FENCED_WRITE_LUA = """
if redis.call('HGET', KEYS[1], 'fence') ~= ARGV[1] then
  return 0
end
for i = 2, #ARGV, 2 do
  redis.call('HSET', KEYS[1], ARGV[i], ARGV[i + 1])
end
return 1
"""

# Leader 纪元计数器：每次获取领导权原子自增，保证任意时刻全局唯一
FENCE_EPOCH_KEY = "world:fence:epoch"


def _decode_baseline_hash(raw: dict[Any, Any]) -> dict[str, str]:
    """容错解码 Redis 事件去重基线哈希（兼容 bytes 与 str 键值）。"""
    decoded = {
        (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
            v.decode("utf-8") if isinstance(v, bytes | bytearray) else str(v)
        )
        for k, v in (raw or {}).items()
    }
    return {
        "time": decoded.get("time", ""),
        "weather": decoded.get("weather", ""),
        "_scenes_json": decoded.get("_scenes_json", ""),
        "_resources_json": decoded.get("_resources_json", ""),
    }


def _parse_tick_id(raw: Any) -> int | None:
    """容错解析 Redis tick_id（兼容 bytes 与 JSON 引号包裹字符串）。"""
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
        cleaned = text.strip().strip('"')
        return int(cleaned) if cleaned else None
    except (TypeError, ValueError):
        return None


def collect_changed_events(
    world_state: dict[str, Any],
    last: dict[str, Any],
    tick_id: int,
) -> tuple[list[WorldEvent], dict[str, str]]:
    """对比世界状态与上次持久化基线，产出差分事件与新基线（纯函数）

    维度语义：
    - time/weather：值变化才写
    - scenes/resources：JSON 序列化（sort_keys）后变化才写
    - events：有活跃事件时始终写入（事件本身即"变化"）
    - 空维度不写（避免初始化阶段写入空载荷）

    Returns:
        (差分事件列表, 新基线字典)
    """
    time_state = world_state.get("time", {})
    weather = world_state.get("weather", "")
    scenes_state = world_state.get("scenes", {})
    resources_state = world_state.get("resources", {})
    events_state = world_state.get("events", {})

    events: list[WorldEvent] = []

    # 时间事件（虚拟时间变化时写入；去除历史 JSON 字符串引号包裹）
    world_time_str = str(time_state.get("world_time", "")).strip()
    if len(world_time_str) >= 2 and world_time_str.startswith('"') and world_time_str.endswith('"'):
        try:
            decoded_wt = json.loads(world_time_str)
            if isinstance(decoded_wt, str):
                world_time_str = decoded_wt
        except (json.JSONDecodeError, TypeError):
            pass
    if world_time_str and world_time_str != str(last.get("time", "")):
        events.append(
            WorldEvent(
                tick_id=tick_id,
                event_type="time",
                event_key="default",
                payload={"virtual_time": world_time_str, "tick_id": tick_id},
            )
        )

    # 天气事件（天气变化时写入；若本 Tick WeatherEvolution 失败，weather 仍是 Redis 原始 dict，须安全解包防写脏串）
    if isinstance(weather, dict):
        raw_w = str(weather.get("weather", "")).strip()
        if len(raw_w) >= 2 and raw_w.startswith('"') and raw_w.endswith('"'):
            try:
                decoded_w = json.loads(raw_w)
                weather_str = decoded_w if isinstance(decoded_w, str) else raw_w
            except (json.JSONDecodeError, TypeError):
                weather_str = raw_w
        else:
            weather_str = raw_w
    else:
        weather_str = str(weather).strip()
    if weather_str and weather_str != str(last.get("weather", "")):
        events.append(
            WorldEvent(
                tick_id=tick_id,
                event_type="weather",
                event_key="default",
                payload={"weather": weather_str},
            )
        )

    # 场景事件（场景状态变化时写入）
    scenes_json = json.dumps(scenes_state, sort_keys=True, default=str)
    if scenes_state and scenes_json != last.get("_scenes_json"):
        events.append(
            WorldEvent(
                tick_id=tick_id,
                event_type="scene",
                event_key="default",
                payload=scenes_state,
            )
        )

    # 资源事件（资源状态变化时写入）
    resources_json = json.dumps(resources_state, sort_keys=True, default=str)
    if resources_state and resources_json != last.get("_resources_json"):
        events.append(
            WorldEvent(
                tick_id=tick_id,
                event_type="resource",
                event_key="default",
                payload=resources_state,
            )
        )

    # 特殊事件（有活跃事件时始终写入）
    if events_state:
        events.append(
            WorldEvent(
                tick_id=tick_id,
                event_type="event",
                event_key="default",
                payload=list(events_state.values()),
            )
        )

    new_baseline = {
        "time": world_time_str,
        "weather": weather_str,
        "_scenes_json": scenes_json,
        "_resources_json": resources_json,
    }
    return (events, new_baseline)


class WorldEngine:
    """世界引擎 - 负责 World Tick 主循环

    使用 Redis 分布式锁实现 Leader Election，确保同一时刻只有一个实例在推进世界状态。
    """

    LOCK_KEY = "world:tick:leader"
    LOCK_TTL = 30  # 锁 TTL（秒）
    LOCK_RENEW_INTERVAL = 10  # 续租间隔（秒）
    # 事件去重基线的持久化 key（重启后恢复，避免重复写入未变化的事件）
    BASELINE_KEY = "world:events:baseline"

    def __init__(self, redis: Redis):
        """初始化 World Engine

        Args:
            redis: Redis 客户端实例
        """
        self.redis = redis
        self.evolutions = default_evolutions()
        self.tick_id = 0
        self.is_leader = False
        self._leader_token: str | None = None  # Leader 锁持有者令牌（compare-and-delete 校验用）
        self._fence_epoch: str | None = None  # 本 leader 的 fencing 纪元（原子写凭据）
        self._stop_event = asyncio.Event()
        self._leader_task: asyncio.Task[None] | None = None
        self._tick_task: asyncio.Task[None] | None = None
        # 上一次持久化的世界状态（用于事件去重，仅在状态变化时写入 world_events）
        self._last_persisted_state: dict[str, Any] = {}

    async def start(self) -> None:
        """启动 World Engine（后台任务）

        创建两个并发任务：
        1. Leader Election 循环：竞争锁、续租
        2. World Tick 循环：推进世界状态

        启动时从 Redis 恢复上次的 tick_id，避免重启后归零。
        """
        # 从 Redis 恢复上次的 tick_id
        try:
            last_tick = await self.redis.hget("world:state", "tick_id")
            parsed_tick = _parse_tick_id(last_tick)
            if parsed_tick is not None:
                self.tick_id = parsed_tick
                logger.info("world_engine_tick_id_restored", tick_id=self.tick_id)
            else:
                logger.info("world_engine_starting_no_previous_tick")
        except Exception as e:
            logger.warning("world_engine_tick_id_restore_failed", error=str(e))

        # 恢复事件去重基线（重启后首轮不重复写入未变化的事件）
        try:
            baseline = await self.redis.hgetall(self.BASELINE_KEY)
            if baseline:
                self._last_persisted_state = _decode_baseline_hash(baseline)
                logger.info("world_events_baseline_restored")
        except Exception as e:
            logger.warning("world_events_baseline_restore_failed", error=str(e))

        # 执行各演化器初始化钩子，单个失败不阻断启动
        for evolution in self.evolutions:
            try:
                await evolution.setup(self.redis)
            except Exception as e:
                logger.warning(
                    "evolution_setup_failed",
                    evolution=evolution.name,
                    error=str(e),
                    exc_info=True,
                )

        # 立即同步 Gauge 指标（避免重启后指标面板显示 #0）
        WORLD_TICK_ID.set(self.tick_id)
        REDIS_CONNECTED.set(1)

        logger.info("world_engine_starting", tick_id=self.tick_id)
        self._leader_task = asyncio.create_task(self._leader_loop())
        self._tick_task = asyncio.create_task(self._tick_loop())

    async def stop(self) -> None:
        """停止 World Engine

        设置停止信号，取消所有后台任务，释放锁
        """
        logger.info("world_engine_stopping", tick_id=self.tick_id, is_leader=self.is_leader)
        self._stop_event.set()

        # 等待任务完成
        if self._leader_task:
            self._leader_task.cancel()
            try:
                await self._leader_task
            except asyncio.CancelledError:
                pass

        if self._tick_task:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except asyncio.CancelledError:
                pass

        # 释放锁（compare-and-delete，仅当仍是本实例持有时才删除）
        # 容错：shutdown 链路中 Redis 可能已断连；锁有 TTL 兜底，不应阻断后续清理
        if self.is_leader and self._leader_token:
            try:
                await release_lock(self.redis, self.LOCK_KEY, self._leader_token)
                logger.info("world_lock_released")
            except Exception as e:
                logger.warning("world_lock_release_failed", error=str(e))
            finally:
                self.is_leader = False

    async def _leader_loop(self) -> None:
        """Leader Election 循环

        持续尝试获取锁，获得锁后定期续租，失去锁后等待重试
        """
        while not self._stop_event.is_set():
            try:
                # 尝试获取锁（写入唯一 token，续租/释放时校验持有者）
                leader_token = uuid4().hex
                acquired = await self.redis.set(
                    self.LOCK_KEY,
                    leader_token,
                    ex=self.LOCK_TTL,
                    nx=True,  # 仅当不存在时设置
                )

                if acquired:
                    self.is_leader = True
                    self._leader_token = leader_token
                    # HA 主备切换同步：接管 Leader 时从 Redis 同步最新 tick_id 与事件去重基线，
                    # 防止备节点仍持启动期旧 tick_id 导致世界时钟倒退及 world_events 唯一键冲突
                    try:
                        raw_tick = await self.redis.hget("world:state", "tick_id")
                        parsed_tick = _parse_tick_id(raw_tick)
                        if parsed_tick is not None:
                            self.tick_id = max(self.tick_id, parsed_tick)
                            WORLD_TICK_ID.set(self.tick_id)
                        baseline = await self.redis.hgetall(self.BASELINE_KEY)
                        if baseline:
                            self._last_persisted_state = _decode_baseline_hash(baseline)
                    except Exception as sync_exc:
                        logger.warning("world_leader_state_sync_failed", error=str(sync_exc))
                    # 领取全局唯一纪元并烙进 world:state，
                    # 后续所有摘要写入必须携带该纪元通过 CAS 校验
                    epoch = int(await self.redis.incr(FENCE_EPOCH_KEY))
                    self._fence_epoch = str(epoch)
                    await self.redis.hset("world:state", "fence", self._fence_epoch)
                    logger.info("world_leader_acquired", tick_id=self.tick_id, fence_epoch=epoch)

                    # 续租循环
                    while not self._stop_event.is_set() and self.is_leader:
                        await asyncio.sleep(self.LOCK_RENEW_INTERVAL)

                        # 安全续租：compare-and-expire，锁易主后不再续租他人的锁
                        renewed = await renew_lock(self.redis, self.LOCK_KEY, leader_token, self.LOCK_TTL)
                        if not renewed:
                            logger.warning("world_leader_lost", tick_id=self.tick_id)
                            self.is_leader = False
                            break

                        logger.debug("world_lock_renewed", tick_id=self.tick_id)
                else:
                    self.is_leader = False
                    # 等待锁过期后重试（加缓冲时间）
                    await asyncio.sleep(self.LOCK_TTL + 5)

            except asyncio.CancelledError:
                logger.info("leader_loop_cancelled")
                raise
            except Exception as e:
                logger.error("leader_loop_error", error=str(e), exc_info=True)
                self.is_leader = False
                await asyncio.sleep(5)

    async def _tick_loop(self) -> None:
        """World Tick 主循环

        定期推进世界状态（仅当成为 Leader 时执行）
        """
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(settings.world_tick_seconds)

                if not self.is_leader:
                    continue

                # Fencing：写路径前确认锁仍归本实例（旧 leader 停顿苏醒防护）
                if not await self._is_still_leader():
                    logger.warning("world_fencing_lost_leadership", tick_id=self.tick_id)
                    self.is_leader = False
                    continue

                self.tick_id += 1
                await self._execute_tick()

            except asyncio.CancelledError:
                logger.info("tick_loop_cancelled")
                raise
            except Exception as e:
                logger.error("tick_loop_error", error=str(e), exc_info=True)

    async def execute_tick(self) -> None:
        """公开入口：推进并执行一次 World Tick（管理接口与远程指令共用）。"""
        if not self.is_leader and hasattr(self.redis, "hget"):
            try:
                parsed_tick = _parse_tick_id(await self.redis.hget("world:state", "tick_id"))
                if parsed_tick is not None:
                    self.tick_id = max(self.tick_id, parsed_tick)
            except Exception as exc:
                logger.debug("world_execute_tick_sync_failed", error=str(exc))
        self.tick_id += 1
        await self._execute_tick()

    async def _is_still_leader(self) -> bool:
        """Fencing 校验：Redis 锁的值仍等于本实例 token 才允许推进世界

        防止旧 leader 因 GC/网络停顿超过锁 TTL 后苏醒，与新 leader 双写
        世界状态（fencing check-then-act 模式；检查与写入非原子，
        但将双写窗口从「整个停顿时长」收窄到「单次检查之后」）。
        """
        if not self.is_leader or not self._leader_token:
            return False
        try:
            current = await self.redis.get(self.LOCK_KEY)
        except Exception as e:
            logger.warning("world_fencing_check_failed_skip_tick", error=str(e))
            return False
        current_str = current.decode("utf-8") if isinstance(current, bytes | bytearray) else current
        return current_str == self._leader_token

    @trace_span("world.tick")
    async def _execute_tick(self) -> None:
        """执行一次 World Tick

        流程：
        1. 读取当前世界状态
        2. 执行所有演化器（按依赖顺序）
        3. 持久化到 Redis
        4. 定期持久化快照到 PostgreSQL
        """
        start_perf = time.perf_counter()
        logger.info("world_tick_start", tick_id=self.tick_id)

        # 更新 Gauge 指标
        WORLD_TICK_ID.set(self.tick_id)
        REDIS_CONNECTED.set(1)

        try:
            # 1. 读取当前世界状态
            world_state = await self._load_world_state()

            # 2. 执行所有演化器（按依赖顺序：时间 → 天气 → 场景 → 资源 → 事件）
            updates: dict[str, dict[str, Any]] = {}
            for evolution in self.evolutions:
                try:
                    # 执行演化，获取状态更新
                    result = await evolution.evolve(self.redis, self.tick_id, world_state)
                    updates[evolution.name] = result

                    # 合并到 world_state，同时同步嵌套维度结构，避免下游读到上一 Tick 的旧嵌套快照
                    world_state.update(result)
                    if "world_time" in result:
                        time_bucket = world_state.get("time")
                        if not isinstance(time_bucket, dict):
                            time_bucket = {}
                            world_state["time"] = time_bucket
                        time_bucket["world_time"] = result["world_time"]
                        if "day_phase" in result:
                            time_bucket["day_phase"] = result["day_phase"]
                        if "season" in result:
                            time_bucket["season"] = result["season"]
                        time_bucket["tick_id"] = self.tick_id
                    if "locations" in result and isinstance(result["locations"], dict):
                        world_state["scenes"] = result["locations"]
                    if "active_events" in result and isinstance(result["active_events"], list):
                        world_state["events"] = {
                            str(ev["id"]): ev for ev in result["active_events"] if isinstance(ev, dict) and ev.get("id")
                        }

                    logger.debug(
                        "evolution_completed",
                        evolution=evolution.name,
                        tick_id=self.tick_id,
                    )
                except Exception as e:
                    logger.error(
                        "evolution_failed",
                        evolution=evolution.name,
                        tick_id=self.tick_id,
                        error=str(e),
                        exc_info=True,
                    )
                    # 继续执行其他演化器，不中断整个 Tick

            # 3. 持久化到 Redis world:state（CAS 纪元失配被拒时立即中止，杜绝旧 Leader 续写 PG 事件/快照）
            saved = await self._save_world_state(world_state)
            if saved is False:
                logger.warning("world_tick_aborted_stale_fence", tick_id=self.tick_id)
                return

            # 4. 每 N Tick 持久化差分事件到 PG（仅状态变化时写入）
            if self.tick_id % settings.world_snapshot_interval == 0:
                await self._save_world_events(world_state)

            # 5. 每 1000 Tick 存一次完整快照（冷启动恢复用）
            if self.tick_id % settings.world_full_snapshot_interval == 0:
                await self._save_world_snapshot(world_state)

            duration = time.perf_counter() - start_perf
            WORLD_TICK_DURATION.observe(duration)
            WORLD_TICK_TOTAL.inc()
            logger.info(
                "world_tick_end",
                tick_id=self.tick_id,
                updates=list(updates.keys()),
                duration_seconds=duration,
            )

        except Exception as e:
            WORLD_TICK_ERRORS.inc()
            logger.error(
                "world_tick_error",
                tick_id=self.tick_id,
                error=str(e),
                exc_info=True,
            )
            raise

    async def _load_world_state(self) -> dict[str, Any]:
        """从 Redis 加载世界状态

        从多个 Redis Hash 中读取各演化器的状态，合并为完整的世界状态

        Returns:
            世界状态字典，包含：
            - tick_id: 当前 Tick ID
            - time: 时间演化器状态
            - weather: 天气演化器状态
            - scenes: 场景演化器状态
            - resources: 资源演化器状态
            - events: 事件演化器状态
        """
        # 批量读取 5 个演化器状态（单次 pipeline RTT 替代 5 次串行往返；兼容无 pipeline 测试替身）
        if hasattr(self.redis, "pipeline"):
            pipe = self.redis.pipeline(transaction=False)
            pipe.hgetall("world:state:time")
            pipe.hgetall("world:state:weather")
            pipe.hgetall("world:state:scenes")
            pipe.hgetall("world:state:resources")
            pipe.hgetall("world:state:events")
            time_state, weather_state, scenes_state, resources_state, events_state = await pipe.execute()
        else:
            time_state = await self.redis.hgetall("world:state:time")
            weather_state = await self.redis.hgetall("world:state:weather")
            scenes_state = await self.redis.hgetall("world:state:scenes")
            resources_state = await self.redis.hgetall("world:state:resources")
            events_state = await self.redis.hgetall("world:state:events")

        # 合并为完整的世界状态
        world_state: dict[str, Any] = {
            "tick_id": self.tick_id,
            "time": dict(time_state) if time_state else {},
            "weather": dict(weather_state) if weather_state else {},
            "scenes": dict(scenes_state) if scenes_state else {},
            "resources": dict(resources_state) if resources_state else {},
            "events": dict(events_state) if events_state else {},
        }

        logger.debug("world_state_loaded", tick_id=self.tick_id)
        return world_state

    async def _save_world_state(self, state: dict[str, Any]) -> bool:
        """保存世界状态到 Redis（返回 False 表示 fencing CAS 失配被拒，调用方应中止后续 PG 持久化）。"""
        # 主哈希存储摘要（优先使用本 Tick 扁平演化结果，去除历史 JSON 引号）
        time_state = state.get("time", {}) if isinstance(state.get("time"), dict) else {}
        raw_world_time = state.get("world_time") or time_state.get("world_time", "")
        world_time_text = str(raw_world_time or "")
        if world_time_text.startswith('"'):
            try:
                decoded = json.loads(world_time_text)
                if isinstance(decoded, str):
                    world_time_text = decoded
            except (json.JSONDecodeError, TypeError):
                pass

        weather_raw = state.get("weather", "sunny")
        temperature = state.get("temperature")
        if isinstance(weather_raw, dict):
            weather = str(weather_raw.get("weather", "sunny")).strip().strip('"') or "sunny"
            if temperature is None:
                temperature = weather_raw.get("temperature")
        else:
            weather = str(weather_raw or "sunny").strip().strip('"') or "sunny"

        mapping: dict[str, str] = {
            "tick_id": str(self.tick_id),
            "world_time": world_time_text,
            "weather": weather,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        if temperature is not None:
            mapping["temperature"] = str(temperature)
        day_phase = state.get("day_phase") or time_state.get("day_phase")
        if day_phase:
            mapping["day_phase"] = str(day_phase).strip('"')
        season = state.get("season") or time_state.get("season")
        if season:
            mapping["season"] = str(season).strip('"')
        clock_mult = state.get("clock_multiplier")
        if clock_mult is None:
            clock_mult = time_state.get("clock_multiplier")
        if clock_mult is not None and str(clock_mult).strip().strip('"'):
            mapping["clock_multiplier"] = str(clock_mult).strip().strip('"')
        clock_mode = state.get("clock_mode") or time_state.get("clock_mode")
        if clock_mode:
            mapping["clock_mode"] = str(clock_mode).strip().strip('"')

        # CAS 原子写——纪元不匹配（本 leader 已被接管）时写入被拒绝，
        # 视同失锁，交由 _leader_loop 的续租失败路径完成状态收敛
        if self._fence_epoch is not None:
            argv: list[str] = [self._fence_epoch]
            for field, value in mapping.items():
                argv.extend([field, value])
            accepted = int(await self.redis.eval(_FENCED_WRITE_LUA, 1, "world:state", *argv))
            if not accepted:
                logger.warning("world_state_write_rejected_stale_fence", tick_id=self.tick_id)
                self.is_leader = False
                return False
        else:
            await self.redis.hset("world:state", mapping=mapping)  # type: ignore[arg-type]

        logger.debug("world_state_saved", tick_id=self.tick_id)
        return True

    async def _save_world_events(self, world_state: dict[str, Any]) -> None:
        """持久化差分事件到 PostgreSQL（仅状态变化时写入）

        事件去重：对比上一次持久化的状态，仅当维度状态发生变化时才写入事件。
        避免每个 Tick 都写入无变化的事件，防止事件风暴（50 角色 × 无变化 Tick
        也会产生大量无用事件）。

        Args:
            world_state: 世界状态字典
        """
        try:
            events, new_baseline = collect_changed_events(world_state, self._last_persisted_state, self.tick_id)

            if events:
                async with db.session() as session:
                    repo = WorldEventRepository(session)
                    await repo.add_batch(events)
                    # session 会自动 commit（session 上下文管理器）

            # 更新去重基线（内存缓存 + Redis 持久化，重启后恢复）
            self._last_persisted_state = new_baseline
            try:
                # redis-py HashCommands.mapping 的值类型标注过窄（str 实际合法），
                # 原 _save_world_events 同位置即有此豁免——第三方库类型缺陷
                await self.redis.hset(self.BASELINE_KEY, mapping=new_baseline)  # type: ignore[arg-type]
            except Exception as e:
                logger.warning("world_events_baseline_persist_failed", error=str(e))

            logger.info("world_events_saved", tick_id=self.tick_id, count=len(events))

        except Exception as e:
            WORLD_TICK_ERRORS.inc()
            logger.error(
                "world_events_save_failed",
                tick_id=self.tick_id,
                error=str(e),
                exc_info=True,
            )
            # 不抛出异常，避免影响主循环，但上报 WORLD_TICK_ERRORS 供告警感知

    async def _save_world_snapshot(self, world_state: dict[str, Any]) -> None:
        """持久化完整世界快照到 PostgreSQL（冷启动恢复用）

        每 1000 Tick 存一次完整状态快照。冷启动时：
        1. 加载最新快照
        2. 回放该 Tick 之后的增量 world_events
        3. 恢复完整世界状态

        这保证冷启动时间恒定，不随运行时长线性增长。
        """
        try:
            time_state = world_state.get("time", {})
            # WeatherEvolution 失败时 weather 仍可能是 Redis 原始字典，须解包防 VARCHAR(20) 截断
            raw_weather = world_state.get("weather", "")
            if isinstance(raw_weather, dict):
                weather_str = str(raw_weather.get("weather", "sunny")).strip().strip('"')
            else:
                weather_str = str(raw_weather or "sunny").strip().strip('"')
            scenes_state = world_state.get("scenes", {})
            resources_state = world_state.get("resources", {})
            events_state = world_state.get("events", {})

            # 解析虚拟时间（兼容 ISO 与历史 JSON 引号包裹，补齐时区）
            raw_time = world_state.get("world_time") or (
                time_state.get("world_time") if isinstance(time_state, dict) else ""
            )
            world_time = parse_world_time(raw_time)

            snapshot = WorldSnapshot(
                tick_id=self.tick_id,
                world_time=world_time,
                weather=weather_str[:20],
                locations=scenes_state if scenes_state else None,
                resources=resources_state if resources_state else None,
                active_events=events_state if events_state else None,
            )

            async with db.session() as session:
                repo = WorldSnapshotRepository(session)
                await repo.add(snapshot)
                # session 会自动 commit

            logger.info("world_snapshot_saved", tick_id=self.tick_id)

        except Exception as e:
            logger.error(
                "world_snapshot_save_failed",
                tick_id=self.tick_id,
                error=str(e),
                exc_info=True,
            )
            # 不抛出异常，避免影响主循环
