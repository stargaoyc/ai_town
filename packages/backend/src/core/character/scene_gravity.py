"""Belief-Weighted Scene Gravity：需求 + 信念 + 社交网络加权场景引力模型（借鉴 CitySim 2025 / AgentSociety 2）。

纯确定性、零额外 LLM 调用的场景引力打分器，在 System 2 决策前为角色计算最值得前往的
Top-K 候选场景及理由：
1. Needs（生理与经济需求）：饥饿→餐饮、疲惫→休息/家、缺钱→打工点、高/低社交能量→热闹/独处；
2. Social Network（社交网络引力）：在场熟人/好友数按关系强度加权；
3. Beliefs & Events（信念事实/活跃计划/职业与性格/活跃事件）：命中计划、双时态事实与进行中微事件（含限量库存余量感知）；
4. Friction & De-crowding（天气距离阻抗与拥挤度去扎堆抑制）：恶劣天气衰减户外，过拥挤场景平滑衰减以降低人群基尼系数。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict

from src.modules.town.schema import Scene, SceneType, is_open_hours

_QUIET_TRAITS = ("内向", "安静", "读书", "阅读", "文艺", "冷静", "社恐", "思考", "书")
_LIVELY_TRAITS = ("活泼", "热情", "开朗", "健谈", "元气", "好奇", "社交", "热闹")
_NATURE_TRAITS = ("自然", "散步", "运动", "慢跑", "摄影", "画画", "写生", "海", "森林")
_OCCUPATION_SCENE_HINTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("咖啡", "甜品", "烘焙", "店员", "服务"), ("cafe",)),
    (("书店", "图书", "作家", "编辑", "文学"), ("bookstore", "library")),
    (("学生", "老师", "教师", "校园"), ("school", "library")),
    (("便利店", "零售", "收银"), ("convenience_store", "shopping_street")),
    (("巫女", "神社", "神职"), ("shrine",)),
    (("园艺", "植物", "护林", "自然", "摄影"), ("park", "forest", "coast")),
)
_BAD_WEATHERS = frozenset({"rainy", "stormy", "snowy"})


class SceneGravityScore(BaseModel):
    """单个候选场景的信念加权引力评分结果。"""

    model_config = ConfigDict(frozen=True)

    scene_id: str
    scene_name: str
    score: float
    travel_minutes: int | None = None
    acquaintance_count: int = 0
    crowdedness: float = 0.0
    reasons: tuple[str, ...] = ()


def _safe_int(mapping: Mapping[str, Any], key: str, default: int) -> int:
    raw = mapping.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        text = (raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)).strip().strip('"')
        return int(float(text)) if text else default
    except (TypeError, ValueError, UnicodeDecodeError):
        return default


def _traits_text(traits: Mapping[str, Any] | None) -> str:
    if not isinstance(traits, Mapping):
        return ""
    tokens: list[str] = []
    for key in ("personality", "interests", "hobbies", "evolved_traits"):
        val = traits.get(key)
        if isinstance(val, list):
            tokens.extend(str(x) for x in val if x)
        elif isinstance(val, str) and val.strip():
            tokens.append(val)
    return " ".join(tokens)


def _dislikes_text(traits: Mapping[str, Any] | None) -> str:
    if not isinstance(traits, Mapping):
        return ""
    val = traits.get("dislikes")
    if isinstance(val, list):
        return " ".join(str(x) for x in val if x)
    return str(val or "")


def rank_scenes_by_gravity(
    *,
    current_location: str,
    scenes: Mapping[str, Scene],
    scene_loader: Any | None = None,
    scene_runtime: Mapping[str, tuple[float, Sequence[str]]] | None = None,
    relations_map: Mapping[str, int] | None = None,
    state: Mapping[str, Any] | None = None,
    character_traits: Mapping[str, Any] | None = None,
    character_occupation: str | None = None,
    plans: Sequence[Any] = (),
    fact_texts: Sequence[str] = (),
    active_events: Sequence[tuple[str, Mapping[str, Any]]] = (),
    limited_stocks: Mapping[str, int] | None = None,
    hour: int = 10,
    is_workday: bool = True,
    weather: str = "sunny",
    weather_move_multiplier: float = 1.0,
    character_id: str | None = None,
    top_k: int = 3,
) -> list[SceneGravityScore]:
    """按 CitySim / AgentSociety 2 信念加权引力公式对候选出行场景排序，返回 Top-K 推荐去处。"""
    if not scenes or top_k <= 0:
        return []

    st = state or {}
    stamina = _safe_int(st, "stamina", 70)
    satiety = _safe_int(st, "satiety", 70)
    social_energy = _safe_int(st, "social_energy", 60)
    money = _safe_int(st, "money", 200)

    rel_map = relations_map or {}
    runtime_map = scene_runtime or {}
    stocks = limited_stocks or {}
    weather_norm = (weather or "sunny").strip().strip('"').lower()
    move_mult = max(0.5, float(weather_move_multiplier or 1.0))
    trait_blob = _traits_text(character_traits)
    dislike_blob = _dislikes_text(character_traits)
    occupation_text = (character_occupation or "").strip()

    plan_texts = [
        f"{getattr(p, 'title', '')} {getattr(p, 'description', '') or ''}"
        for p in (plans or ())[:6]
        if getattr(p, "title", None)
    ]
    fact_lines = [str(line) for line in (fact_texts or ())[:6] if line]

    events_by_scene: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for eid, ev in active_events:
        ev_scene = str(ev.get("scene") or "").strip()
        if ev_scene:
            events_by_scene.setdefault(ev_scene, []).append((eid, ev))

    ranked: list[SceneGravityScore] = []
    for sid, scene in scenes.items():
        if sid == current_location:
            continue
        if scene.workday_only and not is_workday:
            continue
        if not is_open_hours(scene.open_hours, hour):
            continue

        crowdedness, present_ids = runtime_map.get(sid, (0.0, ()))
        is_residential = "residential" in scene.tags
        if not is_residential and crowdedness >= 0.98:
            continue

        activities = set(scene.activities)
        tags = set(scene.tags)
        raw_score = 1.0
        reasons: list[str] = []

        # 1. Needs（生理与经济需求引力）
        if satiety <= 45 and (activities & {"eat", "drink"}):
            hunger_pull = (50 - satiety) / 18.0
            if sid == "home" and money < 30:
                hunger_pull += 1.0
            raw_score += hunger_pull
            reasons.append("可就餐补充体力")

        if stamina <= 40 and (activities & {"sleep", "relax"}):
            rest_pull = (45 - stamina) / 16.0
            if sid == "home" and stamina <= 25:
                rest_pull += 1.4
            raw_score += rest_pull
            reasons.append("适合休息恢复精力")

        if money <= 120 and stamina >= 45 and "work_parttime" in activities:
            raw_score += 2.0
            reasons.append("可兼职赚取金币")

        if social_energy <= 25 and (tags & {"residential", "reading", "bookstore"} or sid in ("forest", "coast")):
            raw_score += 1.2
            reasons.append("安静适合独处充电")
        elif social_energy >= 60 and (activities & {"chat", "event", "festival"}):
            raw_score += 0.7

        # 2. Social Network（同场熟人与好友关系强度引力）
        acq_count = 0
        social_pull = 0.0
        for pid in present_ids:
            if character_id and pid == character_id:
                continue
            strength = rel_map.get(pid, 0)
            if strength >= 20:
                acq_count += 1
                social_pull += 0.6 + (min(strength, 100) / 100.0) * 1.2
        if acq_count > 0:
            energy_scale = 0.35 if social_energy <= 25 else 1.0
            raw_score += min(3.2, social_pull) * energy_scale
            reasons.append(f"有 {acq_count} 位熟人在场")

        # 3. Beliefs & Active Events（活跃计划 + 双时态事实 + 职业/性格偏好 + 进行中微事件）
        if any(scene.name in pt or sid in pt for pt in plan_texts):
            raw_score += 2.8
            reasons.append("契合当前计划")

        matched_fact_lines = [line for line in fact_lines if scene.name in line or sid in line]
        if matched_fact_lines:
            # 按单条事实逐行判定，避免“书店装修”的负向事实跨行污染“咖啡店有新品”的引力评分
            if any(any(neg in line for neg in ("停业", "装修", "关闭")) for line in matched_fact_lines):
                raw_score *= 0.4
                reasons.append("听说近期可能停业")
            else:
                raw_score += 1.1
                reasons.append("近期印象提及")

        for eid, ev in events_by_scene.get(sid, ()):
            ev_name = str(ev.get("name") or "小镇活动")
            lim = ev.get("limited_item")
            if isinstance(lim, Mapping):
                left = stocks.get(eid)
                if left is not None and left <= 0:
                    raw_score += 0.25
                    reasons.append(f"「{ev_name}」今日已售罄")
                else:
                    raw_score += 2.8
                    reasons.append(f"正在举办「{ev_name}」（限量有货）")
            else:
                raw_score += 2.3
                reasons.append(f"正在举办「{ev_name}」")

        if occupation_text:
            for kw_group, preferred_sids in _OCCUPATION_SCENE_HINTS:
                if sid in preferred_sids and any(kw in occupation_text for kw in kw_group):
                    raw_score += 0.65
                    break

        if any(k in trait_blob for k in _QUIET_TRAITS) and (
            tags & {"reading", "bookstore"} or sid in ("library", "bookstore", "forest")
        ):
            raw_score += 0.8
        if any(k in trait_blob for k in _LIVELY_TRAITS) and (activities & {"chat", "shop", "event"}):
            raw_score += 0.7
        if any(k in trait_blob for k in _NATURE_TRAITS) and scene.type == SceneType.OUTDOOR:
            raw_score += 0.7
        if scene.name in dislike_blob:
            raw_score *= 0.45

        # 4. 天气惩罚、拥挤度去扎堆抑制与真实步行耗时距离阻抗
        if weather_norm in _BAD_WEATHERS and scene.type == SceneType.OUTDOOR and scene.weather_affected:
            raw_score *= 0.45
        if not is_residential and crowdedness > 0.45:
            crowd_factor = max(0.35, 1.0 - (crowdedness - 0.45) * 1.1)
            raw_score *= crowd_factor
            if crowdedness >= 0.7:
                reasons.append("略微拥挤")

        base_walk: int | None = None
        if scene_loader is not None and hasattr(scene_loader, "get_travel_time"):
            try:
                base_walk = scene_loader.get_travel_time(current_location, sid)
            except Exception:
                base_walk = None
        effective_walk = max(1, round(base_walk * move_mult)) if base_walk is not None and base_walk > 0 else None
        if effective_walk is not None:
            raw_score /= 1.0 + effective_walk / 25.0

        ranked.append(
            SceneGravityScore(
                scene_id=sid,
                scene_name=scene.name,
                score=round(raw_score, 3),
                travel_minutes=effective_walk,
                acquaintance_count=acq_count,
                crowdedness=round(crowdedness, 2),
                reasons=tuple(dict.fromkeys(reasons))[:4],
            )
        )

    ranked.sort(key=lambda item: (item.score, -int(item.travel_minutes or 99)), reverse=True)
    return ranked[:top_k]


def format_scene_gravity_hints(ranked: Sequence[SceneGravityScore]) -> str:
    """将 Top-K 信念加权场景引力推荐格式化为注入决策 Prompt 的紧凑自然语言段落。"""
    if not ranked:
        return ""
    lines = ["推荐可前往地点（综合需求、熟人、信念/事件与拥挤度）："]
    for item in ranked:
        walk_tag = f" · 步行约{item.travel_minutes}分钟" if item.travel_minutes else ""
        reason_tag = f"（{'；'.join(item.reasons)}）" if item.reasons else ""
        lines.append(f"- {item.scene_name}({item.scene_id}){walk_tag}{reason_tag}")
    return "\n".join(lines)
