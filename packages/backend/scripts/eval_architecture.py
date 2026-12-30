"""RFC-0001 架构离线量化评估基准脚本。

在不依赖外部数据库、Redis 或真实 LLM API 的情况下，对 v1（固定周期全量轮询）
与 v2（动作耗时门控 + System 1/2 双系统 + 原生持久化网关 + O(1) 会话索引）
执行确定性 24 角色 × 1 虚拟日（144 世界 Tick）对比评测，并输出验收报告。

用法：
    cd packages/backend
    uv run python scripts/eval_architecture.py --output ../../docs/archive/rfc/0001-eval-report.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

from redis.asyncio import Redis

# 离线评测占位环境变量，避免 Settings 导入期校验失败
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://eval:eval@localhost/eval")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("OPENAI_API_KEY", "sk-eval-placeholder")
os.environ.setdefault("JWT_SECRET", "eval-secret-0123456789abcdef-0123456789abcdef")

from src.actions import ActionRegistry, register_all
from src.actions.base import apply_cost_fields
from src.core.character.actor import ActorEvent, ActorEventKind, ActorSupervisor, owns_character_shard
from src.core.character.system1 import DecisionPath, evaluate_fast_path, has_physiological_emergency
from src.core.clock import WORLD_TIMEZONE, compute_action_end_time
from src.llm.fallback import ModelSourcePool
from src.llm.prompts import PromptTemplates
from src.modules.schedule.system import ScheduleSystem
from src.modules.town.loader import SceneLoader
from src.observability.emergence import compute_action_entropy, compute_scene_gini
from src.paths import find_project_root


class _NoopRedis:
    """load_configs_sync 仅校验配置不访问 Redis。"""


@dataclass
class SimulationMetrics:
    characters: int
    world_ticks: int
    v1_llm_calls: int
    v2_llm_calls: int
    skip_busy_count: int
    emergency_preempt_count: int
    system1_count: int
    system2_count: int
    v1_duration_compliance_pct: float
    v2_duration_compliance_pct: float
    llm_reduction_pct: float
    fast_path_ratio_pct: float
    prompt_static_prefix_ratio_pct: float
    v1_clients_created_per_1k: int
    v2_clients_created_per_1k: int
    shard_balance_max_skew: int
    actor_serial_violations: int
    action_shannon_entropy: float = 0.0
    action_normalized_entropy: float = 0.0
    scene_crowd_gini: float = 0.0


def _build_registry() -> ActionRegistry:
    root = find_project_root()
    loader = SceneLoader(cast(Redis, _NoopRedis()))
    loader.load_configs_sync(root / "configs" / "scenes.yaml", root / "configs" / "world-map.yaml")
    registry = ActionRegistry(scene_loader=loader)
    register_all(registry)
    return registry


def _measure_prompt_prefix_ratio() -> float:
    prompts = PromptTemplates()
    sys_tpl = prompts.system_templates.get("decision", "")
    user_tpl = prompts.templates.get("decision", "")
    total = len(sys_tpl) + len(user_tpl)
    if total == 0:
        return 0.0
    return round(len(sys_tpl) / total * 100.0, 2)


def _measure_client_pool_reuse() -> tuple[int, int]:
    pool = ModelSourcePool(api_key="sk-eval", base_url="https://api.example.com/v1", model="eval-chat")
    client_ids = {id(pool.get_client(0)) for _ in range(1000)}
    return 1000, len(client_ids)


async def _measure_actor_serialization_and_sharding(num_characters: int, shards: int = 4) -> tuple[int, int]:
    char_ids = [uuid4() for _ in range(num_characters)]
    counts = [sum(1 for cid in char_ids if owns_character_shard(cid, idx, shards)) for idx in range(shards)]
    skew = max(counts) - min(counts)

    inflight: set[UUID] = set()
    violations = 0

    async def handler(cid: UUID, event: ActorEvent) -> None:
        nonlocal violations
        del event
        if cid in inflight:
            violations += 1
        inflight.add(cid)
        await asyncio.sleep(0)
        inflight.discard(cid)

    supervisor = ActorSupervisor(handler, shard_index=0, shard_total=1)
    for cid in char_ids:
        for _ in range(5):
            supervisor.dispatch(cid, ActorEvent(kind=ActorEventKind.TICK))
    await supervisor.drain(timeout=5.0)
    await supervisor.stop_all()
    return skew, violations


def run_simulation(num_characters: int = 24, world_ticks: int = 144, seed: int = 42) -> SimulationMetrics:
    """运行 24 角色 × 1 虚拟日（每 Tick 10 虚拟分钟）离线基准仿真。"""
    rng = random.Random(seed)
    registry = _build_registry()
    schedule = ScheduleSystem()

    schedule_types = ["early_bird", "normal", "night_owl"]
    locations = ["home", "cafe", "library", "park", "shopping_street", "convenience_store"]

    states: list[dict[str, Any]] = []
    char_schedules: list[str] = []
    for idx in range(num_characters):
        states.append(
            {
                "location": locations[idx % len(locations)],
                "stamina": rng.randint(45, 90),
                "satiety": rng.randint(40, 85),
                "mood": "calm",
                "money": rng.randint(200, 800),
                "phone_battery": rng.randint(35, 100),
                "social_energy": rng.randint(40, 85),
                "current_action": None,
            }
        )
        char_schedules.append(schedule_types[idx % len(schedule_types)])

    world_now = datetime(2026, 7, 1, 8, 0, tzinfo=WORLD_TIMEZONE)
    skip_busy = 0
    emergency_preempts = 0
    sys1 = 0
    sys2 = 0
    busy_opportunities = 0
    busy_respected = 0
    action_counts: dict[str, int] = {}

    for _tick in range(world_ticks):
        world_now += timedelta(minutes=10)
        hour = world_now.hour

        for i, state in enumerate(states):
            # 自然生理随虚拟时间缓慢衰减
            state["stamina"] = max(0, state["stamina"] - 1)
            state["satiety"] = max(0, state["satiety"] - 1)

            candidates = registry.get_candidates(state, scene=state["location"])
            is_sleeping = schedule.is_sleeping(char_schedules[i], hour)
            # 模拟 5% 概率外部社交/世界中断
            has_interrupt = rng.random() < 0.05
            is_emergency = has_physiological_emergency(state)

            cur = state.get("current_action")
            was_active = bool(
                isinstance(cur, dict)
                and cur.get("action_id") != "wait"
                and cur.get("virtual_end_time")
                and world_now < datetime.fromisoformat(str(cur["virtual_end_time"]))
            )
            if was_active and not has_interrupt:
                if is_emergency:
                    emergency_preempts += 1
                else:
                    busy_opportunities += 1

            outcome = evaluate_fast_path(
                state=state,
                candidates=candidates,
                world_now=world_now,
                is_sleeping_hour=is_sleeping,
                has_interrupt=has_interrupt,
            )

            if outcome.path == DecisionPath.SKIP_BUSY:
                skip_busy += 1
                if was_active:
                    busy_respected += 1
                continue

            if outcome.path == DecisionPath.SYSTEM1 and outcome.decision is not None:
                sys1 += 1
                chosen_action = registry.get(outcome.decision.action)
            else:
                sys2 += 1
                non_wait = [a for a in candidates if a.id != "wait"]
                chosen_action = rng.choice(non_wait) if non_wait else candidates[0]

            assert chosen_action is not None
            action_counts[chosen_action.id] = action_counts.get(chosen_action.id, 0) + 1
            state.update(apply_cost_fields(state, chosen_action))
            if chosen_action.id == "move":
                state["location"] = rng.choice(locations)
            end_dt = compute_action_end_time(world_now, chosen_action.duration_minutes)
            state["current_action"] = {
                "action_id": chosen_action.id,
                "action_name": chosen_action.name,
                "end_time": end_dt.isoformat(),
                "virtual_end_time": end_dt.isoformat(),
            }

    total_slots = num_characters * world_ticks
    v1_llm_calls = total_slots
    v2_llm_calls = sys2
    llm_reduction = round((1.0 - v2_llm_calls / max(v1_llm_calls, 1)) * 100.0, 2)
    fast_ratio = round((skip_busy + sys1) / max(total_slots, 1) * 100.0, 2)
    v2_compliance = round(busy_respected / max(busy_opportunities, 1) * 100.0, 2)

    prefix_ratio = _measure_prompt_prefix_ratio()
    v1_clients, v2_clients = _measure_client_pool_reuse()
    skew, violations = asyncio.run(_measure_actor_serialization_and_sharding(num_characters))
    entropy_metrics = compute_action_entropy(action_counts)
    final_scene_counts: dict[str, int] = {loc: 0 for loc in locations}
    for st in states:
        loc = str(st.get("location") or "home")
        final_scene_counts[loc] = final_scene_counts.get(loc, 0) + 1
    scene_gini = compute_scene_gini(final_scene_counts)

    return SimulationMetrics(
        characters=num_characters,
        world_ticks=world_ticks,
        v1_llm_calls=v1_llm_calls,
        v2_llm_calls=v2_llm_calls,
        skip_busy_count=skip_busy,
        emergency_preempt_count=emergency_preempts,
        system1_count=sys1,
        system2_count=sys2,
        v1_duration_compliance_pct=0.0,
        v2_duration_compliance_pct=v2_compliance,
        llm_reduction_pct=llm_reduction,
        fast_path_ratio_pct=fast_ratio,
        prompt_static_prefix_ratio_pct=prefix_ratio,
        v1_clients_created_per_1k=v1_clients,
        v2_clients_created_per_1k=v2_clients,
        shard_balance_max_skew=skew,
        actor_serial_violations=violations,
        action_shannon_entropy=entropy_metrics.shannon_entropy,
        action_normalized_entropy=entropy_metrics.normalized_entropy,
        scene_crowd_gini=scene_gini,
    )


def evaluate_checks(m: SimulationMetrics) -> list[tuple[str, str, str, bool]]:
    """按 RFC-0001 门槛校验全部架构指标。"""
    return [
        ("每虚拟日 LLM 调用削减率", f"{m.llm_reduction_pct:.2f}%", ">= 65.00%", m.llm_reduction_pct >= 65.0),
        ("动作耗时遵守率", f"{m.v2_duration_compliance_pct:.2f}%", ">= 98.00%", m.v2_duration_compliance_pct >= 98.0),
        ("System 1 + 忙碌跳过分流率", f"{m.fast_path_ratio_pct:.2f}%", ">= 60.00%", m.fast_path_ratio_pct >= 60.0),
        (
            "decision Prompt 静态前缀占比",
            f"{m.prompt_static_prefix_ratio_pct:.2f}%",
            ">= 20.00%",
            m.prompt_static_prefix_ratio_pct >= 20.0,
        ),
        (
            "每 1000 次请求新建 HTTP 客户端数",
            str(m.v2_clients_created_per_1k),
            "<= 2",
            m.v2_clients_created_per_1k <= 2,
        ),
        ("Actor 并发重入冲突数", str(m.actor_serial_violations), "== 0", m.actor_serial_violations == 0),
        (
            "社会涌现·动作归一化香农熵",
            f"{m.action_normalized_entropy:.4f} (H={m.action_shannon_entropy:.2f})",
            ">= 0.5000",
            m.action_normalized_entropy >= 0.5,
        ),
        (
            "社会涌现·场景人群基尼系数",
            f"{m.scene_crowd_gini:.4f}",
            "<= 0.7000",
            m.scene_crowd_gini <= 0.7,
        ),
    ]


def render_markdown(m: SimulationMetrics) -> str:
    checks = evaluate_checks(m)
    rows = "\n".join(
        f"| {name} | {actual} | {threshold} | {'PASS' if ok else 'FAIL'} |" for name, actual, threshold, ok in checks
    )
    return (
        "# RFC-0001 架构演进离线基准评估报告\n\n"
        f"- **基准场景**：{m.characters} 角色 × {m.world_ticks} 世界 Tick（1 虚拟日，20x 时钟倍率）\n"
        f"- **v1 LLM 调用次数**：{m.v1_llm_calls}\n"
        f"- **v2 LLM 调用次数**：{m.v2_llm_calls}"
        f"（skip_busy={m.skip_busy_count}, emergency_preempt={m.emergency_preempt_count},"
        f" system1={m.system1_count}, system2={m.system2_count}）\n"
        f"- **4 分片角色最大偏移**：{m.shard_balance_max_skew}\n\n"
        "## 验收指标对比\n\n"
        "| 评估指标 | v2 实测 | RFC-0001 门槛 | 状态 |\n"
        "|----------|---------|---------------|------|\n"
        f"{rows}\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="RFC-0001 offline architecture benchmark")
    parser.add_argument("--characters", type=int, default=24)
    parser.add_argument("--ticks", type=int, default=144)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    metrics = run_simulation(args.characters, args.ticks, args.seed)
    content = json.dumps(metrics.__dict__, ensure_ascii=False, indent=2) if args.as_json else render_markdown(metrics)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(content, encoding="utf-8")
    else:
        print(content)

    if not all(ok for _, _, _, ok in evaluate_checks(metrics)):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
