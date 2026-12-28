"""管理端观测聚合模块（从 api/admin.py 抽离）：日志尾部读取、Prometheus 解析与社会涌现健康度统计。"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from typing import Any

from prometheus_client import REGISTRY
from prometheus_client.exposition import generate_latest
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import or_, select
from structlog import get_logger

from src.db.models import Plan, Relation
from src.db.session import db
from src.modules.town.loader import SceneLoader
from src.observability.emergence import (
    compute_action_entropy,
    compute_commitment_fulfillment_rate,
    compute_relation_dispersion,
    compute_scene_gini,
)
from src.observability.logging import _ensure_log_dir

logger = get_logger(__name__)


async def read_recent_log_entries(lines: int, level: str | None = None) -> dict[str, Any]:
    """从 backend.log 尾部高效读取并按级别过滤结构化日志。"""
    log_dir = _ensure_log_dir()
    log_file = log_dir / "backend.log"
    if not log_file.exists():
        return {"data": [], "total": 0, "source": str(log_file)}

    def _read_tail_lines(path: str, max_lines: int, chunk_size: int = 65536) -> list[str]:
        """从文件尾部按块反向 seek 读取最后 max_lines 行，复杂度 O(tail) 与总日志体积无关。"""
        if max_lines <= 0:
            return []
        with open(path, "rb") as f:
            f.seek(0, 2)
            file_size = f.tell()
            if file_size == 0:
                return []
            pos = file_size
            chunks: list[bytes] = []
            newline_count = 0
            while pos > 0 and newline_count <= max_lines:
                read_len = min(chunk_size, pos)
                pos -= read_len
                f.seek(pos)
                data = f.read(read_len)
                chunks.append(data)
                newline_count += data.count(b"\n")
            raw = b"".join(reversed(chunks))
            lines_bytes = raw.splitlines()
            return [line.decode("utf-8", errors="replace") for line in lines_bytes[-max_lines:]]

    scan_window = min(lines * 10, 5000) if level else lines
    recent_lines = await asyncio.to_thread(_read_tail_lines, str(log_file), scan_window)

    logs: list[dict[str, Any]] = []
    for line in reversed(recent_lines):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
            if level and str(entry.get("level", "")).lower() != level.lower():
                continue
            logs.append(entry)
        except json.JSONDecodeError:
            if level and level.lower() != "info":
                continue
            logs.append({"event": line, "level": "info", "timestamp": ""})
        if len(logs) >= lines:
            break

    return {"data": logs, "total": len(logs), "source": str(log_file)}


def parse_prometheus_snapshot() -> dict[str, Any]:
    """解析 Prometheus REGISTRY 为结构化 JSON（跳过 Counter _created 序列）。"""
    raw_text = generate_latest(REGISTRY).decode("utf-8")
    families = list(text_string_to_metric_families(raw_text))

    result: dict[str, Any] = {
        "world": {},
        "characters": {},
        "actions": {},
        "llm": {},
        "memory": {},
        "messages": {},
        "database": {},
        "system": {},
        "http": {},
    }

    for family in families:
        for sample in family.samples:
            sname = sample.name
            if sname.endswith("_created"):
                continue
            labels = sample.labels or {}
            value = sample.value

            if sname == "ai_town_world_tick_total":
                result["world"]["tick_total"] = int(value)
            elif sname == "ai_town_world_tick_errors_total":
                result["world"]["errors_total"] = int(value)
            elif sname == "ai_town_world_tick_id":
                result["world"]["current_tick_id"] = int(value)
            elif sname == "ai_town_world_tick_duration_seconds_sum":
                result["world"]["duration_sum"] = value
            elif sname == "ai_town_world_tick_duration_seconds_count":
                result["world"]["duration_count"] = int(value)
            elif sname == "ai_town_character_tick_total":
                char_id = labels.get("character_id", "unknown")
                result["characters"].setdefault("by_character", defaultdict(int))
                result["characters"]["by_character"][char_id] += int(value)
            elif sname == "ai_town_character_tick_errors_total":
                char_id = labels.get("character_id", "unknown")
                result["characters"].setdefault("errors_by_character", defaultdict(int))
                result["characters"]["errors_by_character"][char_id] += int(value)
            elif sname == "ai_town_decision_path_total":
                path = labels.get("path", "unknown")
                result["characters"].setdefault("decision_paths", {})
                result["characters"]["decision_paths"][path] = result["characters"]["decision_paths"].get(
                    path, 0
                ) + int(value)
            elif sname == "ai_town_action_execution_total":
                action_id = labels.get("action_id", "unknown")
                status = labels.get("status", "unknown")
                result["actions"].setdefault("by_action", {})
                result["actions"]["by_action"].setdefault(action_id, {"success": 0, "failed": 0})
                result["actions"]["by_action"][action_id][status] = result["actions"]["by_action"][action_id].get(
                    status, 0
                ) + int(value)
            elif sname == "ai_town_llm_call_total":
                model = labels.get("model", "unknown")
                status = labels.get("status", "unknown")
                result["llm"].setdefault("calls", {})
                result["llm"]["calls"].setdefault(model, {"success": 0, "failed": 0})
                result["llm"]["calls"][model][status] = result["llm"]["calls"][model].get(status, 0) + int(value)
            elif sname == "ai_town_llm_tokens_total":
                model = labels.get("model", "unknown")
                token_type = labels.get("type", "unknown")
                result["llm"].setdefault("tokens", {})
                result["llm"]["tokens"].setdefault(model, {"prompt": 0, "completion": 0})
                result["llm"]["tokens"][model][token_type] = result["llm"]["tokens"][model].get(token_type, 0) + int(
                    value
                )
            elif sname in ("ai_town_llm_cost_total_usd_total", "ai_town_llm_cost_total_usd"):
                result["llm"]["cost_total_usd"] = float(value)
            elif sname == "ai_town_llm_prompt_cache_tokens_total":
                kind = labels.get("kind", "unknown")
                result["llm"].setdefault("prompt_cache", {"cached": 0, "uncached": 0})
                result["llm"]["prompt_cache"][kind] = result["llm"]["prompt_cache"].get(kind, 0) + int(value)
            elif sname == "ai_town_circuit_breaker_state":
                cap = labels.get("capability", "chat")
                result["llm"].setdefault("circuit_breakers", {})
                result["llm"]["circuit_breakers"][cap] = int(value)
            elif sname == "ai_town_memory_retrieve_cache_total":
                outcome = labels.get("outcome", "unknown")
                result["memory"].setdefault("retrieval_cache", {"hit_local": 0, "hit_redis": 0, "miss": 0})
                result["memory"]["retrieval_cache"][outcome] = result["memory"]["retrieval_cache"].get(
                    outcome, 0
                ) + int(value)
            elif sname == "ai_town_message_processed_total":
                platform = labels.get("platform", "unknown")
                status = labels.get("status", "unknown")
                result["messages"].setdefault("by_platform", {})
                result["messages"]["by_platform"].setdefault(platform, {"success": 0, "failed": 0})
                result["messages"]["by_platform"][platform][status] = result["messages"]["by_platform"][platform].get(
                    status, 0
                ) + int(value)
            elif sname == "ai_town_active_characters":
                result["system"]["active_characters"] = int(value)
            elif sname == "ai_town_redis_connected":
                result["system"]["redis_connected"] = int(value)
            elif sname == "ai_town_town_idle_mode":
                result["system"]["idle_eco_mode"] = int(value)
            elif sname == "ai_town_http_request_total":
                path = labels.get("path", "/")
                status = labels.get("status", "unknown")
                result["http"].setdefault("requests", {})
                result["http"]["requests"].setdefault(path, {"total": 0, "by_status": {}})
                result["http"]["requests"][path]["total"] += int(value)
                result["http"]["requests"][path]["by_status"][status] = result["http"]["requests"][path][
                    "by_status"
                ].get(status, 0) + int(value)

    if "by_character" in result["characters"]:
        result["characters"]["by_character"] = dict(result["characters"]["by_character"])
    if "errors_by_character" in result["characters"]:
        result["characters"]["errors_by_character"] = dict(result["characters"]["errors_by_character"])

    result["characters"]["tick_total"] = sum(result["characters"].get("by_character", {}).values())
    result["llm"]["tokens_total"] = sum(sum(t.values()) for t in result["llm"].get("tokens", {}).values())
    result["llm"]["calls_total"] = sum(sum(c.values()) for c in result["llm"].get("calls", {}).values())
    return result


async def collect_emergence_snapshot(
    actions_by_action: dict[str, dict[str, int]],
    redis: Any | None,
) -> dict[str, Any]:
    """汇总社会仿真健康度指标（动作熵、场景基尼、关系分化度、承诺履约闭环率）。"""
    action_totals = {
        aid: int(counts.get("success", 0)) + int(counts.get("failed", 0)) for aid, counts in actions_by_action.items()
    }
    act_entropy = compute_action_entropy(action_totals)

    from src.runtime import get_scene_loader

    scene_counts: dict[str, int] = {}
    scene_loader = get_scene_loader()
    if scene_loader is not None:
        # 必须以全部注册场景（含 0 人空场景）初始化，否则全员扎堆 1 个场景时 n=1 会误算基尼系数为 0.0
        for sid in scene_loader.get_all_scenes():
            scene_counts[sid] = 0
    if redis is not None:
        raw_vis = await redis.hgetall(SceneLoader.VISITORS_KEY)
        for k, v in (raw_vis or {}).items():
            v_str = (v.decode("utf-8") if isinstance(v, bytes | bytearray) else str(v)).strip().strip('"')
            if v_str.lstrip("-").isdigit():
                sid = k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)
                scene_counts[sid] = max(0, int(v_str))
    scene_gini = compute_scene_gini(scene_counts)

    async with db.session() as em_session:
        rel_rows = (await em_session.execute(select(Relation.strength, Relation.relationship_type))).all()
        strengths = [int(r[0]) for r in rel_rows]
        tiers = [str(r[1]) for r in rel_rows]
        rel_disp = compute_relation_dispersion(strengths, tiers)

        # 优先按 0028 结构化列 source_user_id 统计，同时兼容迁移前历史承诺计划
        commitment_rows = (
            await em_session.execute(
                select(Plan.status).where(
                    or_(Plan.source_user_id.is_not(None), Plan.reason.like("与远方朋友%聊天时的约定"))
                )
            )
        ).all()
        total_commitments = len(commitment_rows)
        completed_commitments = sum(1 for (st,) in commitment_rows if st == "completed")
        fulfillment_rate = compute_commitment_fulfillment_rate(total_commitments, completed_commitments)

    return {
        "action_shannon_entropy": act_entropy.shannon_entropy,
        "action_normalized_entropy": act_entropy.normalized_entropy,
        "dominant_action": act_entropy.dominant_action,
        "dominant_action_share": act_entropy.dominant_share,
        "scene_crowd_gini": scene_gini,
        "relation_mean_strength": rel_disp.mean_strength,
        "relation_std_strength": rel_disp.std_strength,
        "relation_tier_entropy": rel_disp.tier_entropy,
        "relation_best_friend_ratio": rel_disp.best_friend_ratio,
        "relation_total_edges": rel_disp.total_edges,
        "commitments_total": total_commitments,
        "commitments_completed": completed_commitments,
        "commitment_fulfillment_rate": fulfillment_rate,
    }
