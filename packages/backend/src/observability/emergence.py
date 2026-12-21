"""社会仿真健康度量化观测指标（Emergence Telemetry）。

提供零 LLM 成本的纯确定性统计原语，用于监测长期运行下的模式坍缩、机械循环与人群分布失衡：
1. 动作香农熵（Action Shannon Entropy & Normalized Entropy）：衡量行为多样性；
2. 关系网络分化度（Relation Dispersion）：衡量是否全员坍缩为单一关系等级；
3. 场景人群基尼系数（Scene Crowd Gini）：衡量居民是否扎堆单一场景；
4. 承诺履约率（Commitment Fulfillment Rate）：衡量对话承诺转化为已完成计划的闭环率。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class ActionEntropyMetrics:
    """动作分布香农熵与主导行为统计。"""

    shannon_entropy: float
    normalized_entropy: float
    unique_actions: int
    total_actions: int
    dominant_action: str | None
    dominant_share: float


@dataclass(frozen=True)
class RelationDispersionMetrics:
    """关系网络强度分化度与等级熵统计。"""

    mean_strength: float
    std_strength: float
    tier_entropy: float
    best_friend_ratio: float
    total_edges: int


def compute_action_entropy(action_counts: Mapping[str, int]) -> ActionEntropyMetrics:
    """计算行为分布的香农熵与归一化熵（0.0 = 完全单调重复，1.0 = 完全均匀多样）。"""
    filtered = {k: int(v) for k, v in action_counts.items() if int(v) > 0}
    total = sum(filtered.values())
    if total == 0:
        return ActionEntropyMetrics(
            shannon_entropy=0.0,
            normalized_entropy=0.0,
            unique_actions=0,
            total_actions=0,
            dominant_action=None,
            dominant_share=0.0,
        )

    entropy = 0.0
    for count in filtered.values():
        p = count / total
        entropy -= p * math.log2(p)

    unique = len(filtered)
    max_entropy = math.log2(unique) if unique > 1 else 1.0
    normalized = entropy / max_entropy if unique > 1 else 0.0
    dominant_action, dominant_count = max(filtered.items(), key=lambda pair: pair[1])
    return ActionEntropyMetrics(
        shannon_entropy=round(entropy, 4),
        normalized_entropy=round(max(0.0, min(1.0, normalized)), 4),
        unique_actions=unique,
        total_actions=total,
        dominant_action=dominant_action,
        dominant_share=round(dominant_count / total, 4),
    )


def compute_scene_gini(scene_counts: Mapping[str, int | float] | Sequence[int | float]) -> float:
    """计算场景人群分布基尼系数（0.0 = 完全均匀分散，接近 1.0 = 严重扎堆单场景）。"""
    raw_values = scene_counts.values() if isinstance(scene_counts, Mapping) else scene_counts
    values = sorted(max(0.0, float(v)) for v in raw_values)
    n = len(values)
    total = sum(values)
    if n <= 1 or total <= 0:
        return 0.0
    weighted_sum = sum((idx + 1) * val for idx, val in enumerate(values))
    gini = (2.0 * weighted_sum) / (n * total) - (n + 1) / n
    return round(max(0.0, min(1.0, gini)), 4)


def compute_relation_dispersion(
    strengths: Sequence[int | float],
    tiers: Sequence[str] | None = None,
) -> RelationDispersionMetrics:
    """计算关系网络分化度：强度均值/标准差、等级香农熵与 best_friend 占比。"""
    n = len(strengths)
    if n == 0:
        return RelationDispersionMetrics(
            mean_strength=0.0,
            std_strength=0.0,
            tier_entropy=0.0,
            best_friend_ratio=0.0,
            total_edges=0,
        )
    vals = [float(s) for s in strengths]
    mean = sum(vals) / n
    variance = sum((v - mean) ** 2 for v in vals) / n
    std = math.sqrt(variance)

    tier_counts: dict[str, int] = {}
    if tiers:
        for t in tiers:
            key = str(t or "stranger")
            tier_counts[key] = tier_counts.get(key, 0) + 1
    else:
        for v in vals:
            t = (
                "best_friend"
                if v >= 90
                else "close_friend"
                if v >= 70
                else "friend"
                if v >= 40
                else "acquaintance"
                if v >= 20
                else "stranger"
            )
            tier_counts[t] = tier_counts.get(t, 0) + 1

    tier_total = sum(tier_counts.values())
    tier_entropy = 0.0
    if tier_total > 0:
        for cnt in tier_counts.values():
            p = cnt / tier_total
            tier_entropy -= p * math.log2(p)
    best_ratio = tier_counts.get("best_friend", 0) / max(tier_total, 1)

    return RelationDispersionMetrics(
        mean_strength=round(mean, 2),
        std_strength=round(std, 2),
        tier_entropy=round(tier_entropy, 4),
        best_friend_ratio=round(best_ratio, 4),
        total_edges=n,
    )


def compute_commitment_fulfillment_rate(total_commitments: int, completed_commitments: int) -> float:
    """计算承诺履约率（0.0–1.0；无承诺时返回 1.0 表示无违约）。"""
    if total_commitments <= 0:
        return 1.0
    return round(max(0.0, min(1.0, completed_commitments / total_commitments)), 4)
