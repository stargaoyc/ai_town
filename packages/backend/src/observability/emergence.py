"""长程社会仿真涌现量化指标（Emergence Telemetry）。

纯确定性数学统计（零 LLM 成本），用于量化监测多智能体社会是否健康演化、
是否陷入机械循环（Mode Collapse）或全员礼貌坍缩：
1. 动作香农熵（Action Shannon Entropy & Normalized Diversity [0, 1]）；
2. 关系网络分化度（强度标准差 + best_friend 坍缩率）；
3. 场景人群基尼系数（Scene Crowd Gini [0, 1]，越低越均衡）；
4. 对话承诺履约率（Commitment Fulfillment Rate %）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EmergenceMetrics:
    """社会仿真健康度快照。"""

    action_entropy_bits: float
    action_diversity_norm: float
    unique_actions_used: int
    relation_mean_strength: float
    relation_std_strength: float
    best_friend_collapse_ratio: float
    scene_crowd_gini: float
    commitment_total: int
    commitment_completed: int
    commitment_fulfillment_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_entropy_bits": self.action_entropy_bits,
            "action_diversity_norm": self.action_diversity_norm,
            "unique_actions_used": self.unique_actions_used,
            "relation_mean_strength": self.relation_mean_strength,
            "relation_std_strength": self.relation_std_strength,
            "best_friend_collapse_ratio": self.best_friend_collapse_ratio,
            "scene_crowd_gini": self.scene_crowd_gini,
            "commitment_total": self.commitment_total,
            "commitment_completed": self.commitment_completed,
            "commitment_fulfillment_pct": self.commitment_fulfillment_pct,
        }


def compute_action_entropy(action_counts: Mapping[str, int]) -> tuple[float, float, int]:
    """计算动作分布香农熵（bits）与归一化多样性 [0, 1]。"""
    positive = [c for c in action_counts.values() if c > 0]
    total = sum(positive)
    k = len(positive)
    if total == 0 or k == 0:
        return 0.0, 0.0, 0
    if k == 1:
        return 0.0, 0.0, 1
    entropy = -sum((c / total) * math.log2(c / total) for c in positive)
    max_entropy = math.log2(k)
    norm = entropy / max_entropy if max_entropy > 0 else 0.0
    return round(entropy, 4), round(norm, 4), k


def compute_relation_dispersion(strengths: Sequence[int | float]) -> tuple[float, float, float]:
    """计算关系网络均值、标准差与 best_friend（>=90）坍缩比例。"""
    if not strengths:
        return 0.0, 0.0, 0.0
    vals = [float(s) for s in strengths]
    n = len(vals)
    mean = sum(vals) / n
    variance = sum((v - mean) ** 2 for v in vals) / n
    std = math.sqrt(variance)
    collapse = sum(1 for v in vals if v >= 90.0) / n
    return round(mean, 2), round(std, 2), round(collapse, 4)


def compute_scene_gini(scene_counts: Sequence[int | float]) -> float:
    """计算场景人群分布基尼系数（0 = 完全均匀，趋近 1 = 极端扎堆单场景）。"""
    vals = sorted(max(0.0, float(v)) for v in scene_counts)
    n = len(vals)
    total = sum(vals)
    if n <= 1 or total <= 0:
        return 0.0
    weighted = sum((2 * (idx + 1) - n - 1) * v for idx, v in enumerate(vals))
    gini = weighted / (n * total)
    return round(max(0.0, min(1.0, gini)), 4)


def compute_commitment_fulfillment(total: int, completed: int) -> float:
    """计算对话承诺计划的履约百分比（无承诺时返回 100.0 作为中性基线）。"""
    if total <= 0:
        return 100.0
    return round(max(0, min(completed, total)) / total * 100.0, 2)


def build_emergence_metrics(
    *,
    action_counts: Mapping[str, int],
    relation_strengths: Sequence[int | float],
    scene_counts: Sequence[int | float],
    commitment_total: int = 0,
    commitment_completed: int = 0,
) -> EmergenceMetrics:
    """聚合全部社会仿真涌现健康度指标。"""
    entropy, norm, unique_k = compute_action_entropy(action_counts)
    rel_mean, rel_std, rel_collapse = compute_relation_dispersion(relation_strengths)
    gini = compute_scene_gini(scene_counts)
    fulfill_pct = compute_commitment_fulfillment(commitment_total, commitment_completed)
    return EmergenceMetrics(
        action_entropy_bits=entropy,
        action_diversity_norm=norm,
        unique_actions_used=unique_k,
        relation_mean_strength=rel_mean,
        relation_std_strength=rel_std,
        best_friend_collapse_ratio=rel_collapse,
        scene_crowd_gini=gini,
        commitment_total=commitment_total,
        commitment_completed=commitment_completed,
        commitment_fulfillment_pct=fulfill_pct,
    )
