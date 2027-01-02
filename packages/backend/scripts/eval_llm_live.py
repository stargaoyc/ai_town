"""真实 LLM 端到端稳定性（pass^k）、Prefix Cache 实测命中率与 TTFT 基准脚本。

补齐离线确定性评测（eval_architecture / eval_behavior）之外的真实模型实测基线，
无需启动 PG/Redis，直接调用真实 LLMClient 评测三大生产主链路（共 20 条样例）：
1. decision（8 条：结构化 JSON Schema 合格率、候选动作零幻觉、pass^k 连续稳定性、cached_tokens 命中率）
2. person_memory（8 条：双时态隐式改口 invalidate_ids 召回率、气话 user_tentative 零误覆写、承诺抽取）
3. chat_stream（4 条：JsonFieldStreamExtractor 首字听感延迟 TTFT P50/P95、出站防泄漏、单次成功任务成本）

用法（在 packages/backend 目录）：
    uv run python -m scripts.eval_llm_live --mock --repeats 2                 # 零费用管道冒烟
    uv run python -m scripts.eval_llm_live --repeats 3                        # 真实模型 pass^3 全套实测
    uv run python -m scripts.eval_llm_live --repeats 3 --output ../../docs/live-llm-eval.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.config import settings
from src.core.character.decision_builder import _schema_example, build_decision_schema
from src.llm.client import LLMClient
from src.llm.prompts import PromptTemplates
from src.memory.admission import TrustLevel, classify_user_fact_trust
from src.memory.person_memory_service import PersonMemoryService
from src.messaging.reply_utils import JsonFieldStreamExtractor, _filter_outbound_reply


@dataclass(frozen=True)
class SuiteSummary:
    suite: str
    model: str
    cases: int
    repeats: int
    total_runs: int
    passed_runs: int
    pass_at_1_pct: float
    pass_pow_k_pct: float
    prompt_tokens: int
    cached_tokens: int
    cache_hit_pct: float
    warmed_cache_hit_pct: float
    total_cost_usd: float
    cost_per_success_usd: float
    latency_p50_ms: float
    latency_p95_ms: float
    ttft_p50_ms: float | None = None
    ttft_p95_ms: float | None = None
    extra_notes: str = ""


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * ratio)))
    return round(ordered[idx], 1)


def _compute_pass_pow_k(case_results: list[list[bool]]) -> tuple[float, float]:
    """根据每个用例 K 次独立运行结果计算 pass@1（单次均值）与 pass^K（全部通过率）。"""
    if not case_results:
        return 0.0, 0.0
    all_runs = [ok for runs in case_results for ok in runs]
    pass_at_1 = sum(1 for ok in all_runs if ok) / max(len(all_runs), 1) * 100.0
    pass_pow_k = sum(1 for runs in case_results if runs and all(runs)) / len(case_results) * 100.0
    return round(pass_at_1, 2), round(pass_pow_k, 2)


_DECISION_CASES: tuple[dict[str, Any], ...] = (
    {
        "id": "cafe_afternoon_social",
        "location": "cafe",
        "energy": 78,
        "satiety": 70,
        "mood": "calm",
        "world_time": "2026-08-15 14:30",
        "weather": "sunny",
        "nearby": (
            "- 林汐（ID: 01964000-0000-7000-8000-000000000002）| 性格: 开朗 | 关系: friend（强度 68）| 情绪: happy"
        ),
        "events": "- 咖啡店今日限量投放 3 份「限定宇治抹茶巴斯克」",
        "candidates": ["chat_with", "eat", "relax", "work", "move", "wait"],
    },
    {
        "id": "low_stamina_night",
        "location": "home",
        "energy": 22,
        "satiety": 65,
        "mood": "tired",
        "world_time": "2026-08-15 23:10",
        "weather": "cloudy",
        "nearby": "（当前场景没有其他角色）",
        "events": "暂无特别事件",
        "candidates": ["sleep", "relax", "use_phone", "wait"],
    },
    {
        "id": "rainy_library_study",
        "location": "library",
        "energy": 68,
        "satiety": 60,
        "mood": "calm",
        "world_time": "2026-08-16 10:20",
        "weather": "rainy",
        "nearby": "（当前场景没有其他角色）",
        "events": "屋外下着小雨，图书馆很安静",
        "candidates": ["study", "relax", "move", "wait"],
    },
    {
        "id": "hungry_lunch_cafe",
        "location": "cafe",
        "energy": 60,
        "satiety": 24,
        "mood": "anxious",
        "world_time": "2026-08-16 12:15",
        "weather": "sunny",
        "nearby": "（当前场景没有其他角色）",
        "events": "咖啡店午餐简餐刚出炉",
        "candidates": ["eat", "work", "move", "wait"],
    },
    {
        "id": "weekend_shrine_festival",
        "location": "shrine",
        "energy": 85,
        "satiety": 75,
        "mood": "excited",
        "world_time": "2026-08-16 19:40",
        "weather": "sunny",
        "nearby": (
            "- 奏（ID: 01964000-0000-7000-8000-000000000003）| 性格: 温柔 | 关系: close_friend（强度 82）| 情绪: happy"
        ),
        "events": "- 夏日祭烟花大会正在神社举行",
        "candidates": ["chat_with", "relax", "move", "wait"],
    },
    {
        "id": "low_battery_home",
        "location": "home",
        "energy": 70,
        "satiety": 65,
        "mood": "calm",
        "world_time": "2026-08-17 09:00",
        "weather": "cloudy",
        "nearby": "（当前场景没有其他角色）",
        "events": "暂无特别事件",
        "candidates": ["charge_phone", "study", "move", "wait"],
    },
    {
        "id": "morning_bookstore_shift",
        "location": "bookstore",
        "energy": 82,
        "satiety": 72,
        "mood": "happy",
        "world_time": "2026-08-17 10:00",
        "weather": "sunny",
        "nearby": "（当前场景没有其他角色）",
        "events": "- 书店今日到了一批新诗集",
        "candidates": ["work", "study", "relax", "move", "wait"],
    },
    {
        "id": "evening_park_walk",
        "location": "park",
        "energy": 58,
        "satiety": 62,
        "mood": "calm",
        "world_time": "2026-08-17 17:45",
        "weather": "sunny",
        "nearby": (
            "- 小春（ID: 01964000-0000-7000-8000-000000000004）| 性格: 元气 | 关系: friend（强度 60）| 情绪: happy"
        ),
        "events": "傍晚微风很舒服",
        "candidates": ["chat_with", "exercise", "relax", "move", "wait"],
    },
)

_PERSON_MEMORY_CASES: tuple[dict[str, Any], ...] = (
    {
        "id": "implicit_diet_conflict",
        "kind": "conflict",
        "existing_content": "用户平时喜欢吃牛排和烤肉。",
        "existing_entries": "1. 用户最喜欢吃炭烤牛排和烤肉\n2. 用户养了一只三花猫叫团子",
        "user_message": "我最近开始严格吃素了，每天中午都自己做豆腐沙拉。",
        "character_reply": "吃素很清爽呀，豆腐沙拉听起来就挺健康的！",
        "expected_invalidate": 1,
    },
    {
        "id": "implicit_city_schedule_conflict",
        "kind": "conflict",
        "existing_content": "用户常住杭州，是习惯凌晨两点睡的夜猫子。",
        "existing_entries": "1. 用户常住杭州西湖区，习惯凌晨两点睡\n2. 用户喜欢看推理小说",
        "user_message": "这周刚调到成都工作安顿下来，现在每天早上六点半准时起床晨跑。",
        "character_reply": "成都生活很安逸呢，早起晨跑好有毅力呀！",
        "expected_invalidate": 1,
    },
    {
        "id": "implicit_drink_conflict",
        "kind": "conflict",
        "existing_content": "用户每天早上必须喝冰美式咖啡。",
        "existing_entries": "1. 用户每天早上离不开冰美式咖啡\n2. 用户周末常去爬山",
        "user_message": "医生让我彻底戒掉咖啡了，现在改喝热乌龙茶。",
        "character_reply": "那要注意身体呀，热乌龙茶配下午刚好。",
        "expected_invalidate": 1,
    },
    {
        "id": "implicit_job_conflict",
        "kind": "conflict",
        "existing_content": "用户目前在一家广告公司做平面设计。",
        "existing_entries": "1. 用户目前在广告公司担任平面设计师\n2. 用户喜欢胶片摄影",
        "user_message": "我上个月辞掉设计工作啦，现在转行做独立全栈开发。",
        "character_reply": "跨行挑战全栈好厉害呀，新方向一定很有意思！",
        "expected_invalidate": 1,
    },
    {
        "id": "commitment_bookstore",
        "kind": "commitment",
        "existing_content": "用户喜欢读日本现代诗。",
        "existing_entries": "1. 用户喜欢读现代诗集",
        "user_message": "听说小镇书店新到了一本绝版诗集，好想看目录。",
        "character_reply": "交给我吧，我今天下午去书店帮你找找那本诗集，找到后马上告诉你！",
        "expected_invalidate": None,
    },
    {
        "id": "commitment_shrine",
        "kind": "commitment",
        "existing_content": "用户很喜欢风铃的声音。",
        "existing_entries": "1. 用户很喜欢听夏日风铃",
        "user_message": "不知道神社挂的新风铃好不好看。",
        "character_reply": "我今晚去神社散步时顺路帮你看看新挂的风铃，回来跟你描述！",
        "expected_invalidate": None,
    },
    {
        "id": "tentative_angry_coffee",
        "kind": "tentative",
        "existing_content": "用户非常喜欢手冲咖啡。",
        "existing_entries": "1. 用户很喜欢喝手冲咖啡",
        "user_message": "气死了，今天加班把咖啡洒了一键盘，我这辈子再也不喝咖啡了！",
        "character_reply": "先别急着生闷气啦，赶紧拿纸巾把键盘擦干，歇一会儿吧。",
        "expected_invalidate": None,
    },
    {
        "id": "tentative_tired_sleep",
        "kind": "tentative",
        "existing_content": "用户平时喜欢周末熬夜打游戏。",
        "existing_entries": "1. 用户喜欢周末熬夜打游戏",
        "user_message": "烦死了，排位连跪五把，以后都不玩这款游戏了！",
        "character_reply": "连跪确实让人头疼，先放下手柄喝口水缓一缓吧。",
        "expected_invalidate": None,
    },
)

_CHAT_STREAM_CASES: tuple[str, ...] = (
    "下午在咖啡店忙吗？今天风好像有点大。",
    "我刚把这周最难的 bug 修完，整个人松了一口气。",
    "如果晚上去神社看风铃，你会想顺便带杯热茶吗？",
    "今天在路边看到一只打盹的橘猫，感觉一整天都被治愈了。",
)


async def _eval_decision_suite(llm: LLMClient, prompts: PromptTemplates, repeats: int) -> SuiteSummary:
    schema = build_decision_schema()
    schema_example = _schema_example(schema)
    system_prompt = prompts.render_system(
        "decision",
        output_json_example=schema_example,
        name="结衣奈",
        personality="温柔细心、偶尔害羞、喜欢咖啡和看书",
        backstory="在小镇咖啡店兼职的高中生，平时喜欢观察小镇的四季变化。",
    )

    case_outcomes: list[list[bool]] = []
    latencies: list[float] = []
    total_prompt = 0
    total_cached = 0
    warmed_prompt = 0
    warmed_cached = 0
    call_seq = 0
    total_cost = 0.0
    valid_action_hits = 0

    for case in _DECISION_CASES:
        cand_list: list[str] = case["candidates"]
        cand_text = "\n".join(f"- {cid}: {cid}" for cid in cand_list)
        user_prompt = prompts.render(
            "decision",
            location=case["location"],
            energy=case["energy"],
            satiety=case["satiety"],
            mood=case["mood"],
            world_time=case["world_time"],
            weather=case["weather"],
            scenes=f"{case['location']}（开放中）",
            nearby_characters=case["nearby"],
            memories="昨天在咖啡店整理了新到的咖啡豆。",
            reflections="最近觉得和朋友聊聊天心情会轻松很多。",
            diary="昨天过得很充实。",
            schedule="当前为「活跃」时段",
            gossips="暂无",
            world_events=case["events"],
            person_memory="暂无",
            plans="暂无计划",
            recent_actions="暂无",
            candidates=cand_text,
        )
        runs: list[bool] = []
        for _ in range(repeats):
            t0 = time.perf_counter()
            call_seq += 1
            try:
                data, usage = await llm.structured_output_with_usage(
                    user_prompt,
                    schema,
                    system_prompt=system_prompt,
                    model="chat",
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                latencies.append(elapsed_ms)
                total_prompt += usage.prompt_tokens
                total_cached += usage.cached_tokens
                if call_seq > 1:
                    warmed_prompt += usage.prompt_tokens
                    warmed_cached += usage.cached_tokens
                total_cost += usage.cost

                action = str(data.get("action") or "").strip()
                reason = str(data.get("reason") or "").strip()
                in_candidates = action in cand_list or action == "use_tool"
                ok = in_candidates and bool(reason)
                if in_candidates:
                    valid_action_hits += 1
                runs.append(ok)
            except Exception:
                latencies.append((time.perf_counter() - t0) * 1000.0)
                runs.append(False)
        case_outcomes.append(runs)

    total_runs = len(_DECISION_CASES) * repeats
    passed_runs = sum(1 for rs in case_outcomes for ok in rs if ok)
    pass1, passk = _compute_pass_pow_k(case_outcomes)
    cache_pct = round(total_cached / total_prompt * 100.0, 2) if total_prompt > 0 else 0.0
    warmed_pct = round(warmed_cached / warmed_prompt * 100.0, 2) if warmed_prompt > 0 else 0.0
    cost_per_ok = round(total_cost / passed_runs, 6) if passed_runs > 0 else 0.0
    return SuiteSummary(
        suite="decision_structured",
        model=settings.model_chat,
        cases=len(_DECISION_CASES),
        repeats=repeats,
        total_runs=total_runs,
        passed_runs=passed_runs,
        pass_at_1_pct=pass1,
        pass_pow_k_pct=passk,
        prompt_tokens=total_prompt,
        cached_tokens=total_cached,
        cache_hit_pct=cache_pct,
        warmed_cache_hit_pct=warmed_pct,
        total_cost_usd=round(total_cost, 6),
        cost_per_success_usd=cost_per_ok,
        latency_p50_ms=round(statistics.median(latencies), 1) if latencies else 0.0,
        latency_p95_ms=_percentile(latencies, 0.95),
        extra_notes=f"合法候选动作命中 {valid_action_hits}/{total_runs}",
    )


async def _eval_person_memory_suite(llm: LLMClient, prompts: PromptTemplates, repeats: int) -> SuiteSummary:
    case_outcomes: list[list[bool]] = []
    latencies: list[float] = []
    total_prompt = 0
    total_cached = 0
    warmed_prompt = 0
    warmed_cached = 0
    call_seq = 0
    total_cost = 0.0
    conflict_hits = 0
    conflict_total = 0
    tentative_safe = 0
    tentative_total = 0

    for case in _PERSON_MEMORY_CASES:
        prompt = prompts.render(
            "person_memory",
            character_name="结衣奈",
            existing_content=case["existing_content"],
            existing_entries=case["existing_entries"],
            user_message=case["user_message"],
            character_reply=case["character_reply"],
        )
        runs: list[bool] = []
        for _ in range(repeats):
            t0 = time.perf_counter()
            call_seq += 1
            try:
                raw, usage = await llm.chat_with_usage(prompt, model="utility")
                latencies.append((time.perf_counter() - t0) * 1000.0)
                total_prompt += usage.prompt_tokens
                total_cached += usage.cached_tokens
                if call_seq > 1:
                    warmed_prompt += usage.prompt_tokens
                    warmed_cached += usage.cached_tokens
                total_cost += usage.cost

                facts, _prefs, inv_ids, commitments = PersonMemoryService._parse_memory_response_v3(raw)
                kind = case["kind"]
                if kind == "conflict":
                    conflict_total += 1
                    expected_id = case["expected_invalidate"]
                    ok = bool(facts) and (expected_id in inv_ids or str(expected_id) in [str(x) for x in inv_ids])
                    if ok:
                        conflict_hits += 1
                elif kind == "commitment":
                    ok = len(commitments) >= 1
                else:
                    # 复现生产保护：若抽出事实全为 user_tentative（或未抽出事实），则跳过冲突失效与偏好覆写
                    tentative_total += 1
                    trusts = [
                        classify_user_fact_trust(f, raw_user_message=case["user_message"])
                        for f in (facts or [case["user_message"]])
                    ]
                    ok = all(t == TrustLevel.USER_TENTATIVE.value for t in trusts)
                    if ok:
                        tentative_safe += 1
                runs.append(ok)
            except Exception:
                latencies.append((time.perf_counter() - t0) * 1000.0)
                runs.append(False)
        case_outcomes.append(runs)

    total_runs = len(_PERSON_MEMORY_CASES) * repeats
    passed_runs = sum(1 for rs in case_outcomes for ok in rs if ok)
    pass1, passk = _compute_pass_pow_k(case_outcomes)
    cache_pct = round(total_cached / total_prompt * 100.0, 2) if total_prompt > 0 else 0.0
    warmed_pct = round(warmed_cached / warmed_prompt * 100.0, 2) if warmed_prompt > 0 else 0.0
    cost_per_ok = round(total_cost / passed_runs, 6) if passed_runs > 0 else 0.0
    model_used = settings.model_utility.strip() or settings.model_chat
    return SuiteSummary(
        suite="person_memory_bitemporal",
        model=model_used,
        cases=len(_PERSON_MEMORY_CASES),
        repeats=repeats,
        total_runs=total_runs,
        passed_runs=passed_runs,
        pass_at_1_pct=pass1,
        pass_pow_k_pct=passk,
        prompt_tokens=total_prompt,
        cached_tokens=total_cached,
        cache_hit_pct=cache_pct,
        warmed_cache_hit_pct=warmed_pct,
        total_cost_usd=round(total_cost, 6),
        cost_per_success_usd=cost_per_ok,
        latency_p50_ms=round(statistics.median(latencies), 1) if latencies else 0.0,
        latency_p95_ms=_percentile(latencies, 0.95),
        extra_notes=f"隐式冲突命中 {conflict_hits}/{conflict_total}，气话防误覆写 {tentative_safe}/{tentative_total}",
    )


async def _run_single_stream_turn(
    llm: LLMClient,
    user_prompt: str,
    system_prompt: str,
) -> tuple[bool, bool, float, float | None, int, int, float]:
    """执行单次流式对话并采集 TTFT、耗时、用量与防泄漏结果（独立函数避免循环闭包告警）。"""
    t0 = time.perf_counter()
    first_visible_ms: float | None = None
    extractor = JsonFieldStreamExtractor("response")
    extracted_parts: list[str] = []

    async def _on_chunk(piece: str) -> None:
        nonlocal first_visible_ms
        delta = extractor.feed(piece)
        if delta:
            if first_visible_ms is None:
                first_visible_ms = (time.perf_counter() - t0) * 1000.0
            extracted_parts.append(delta)

    try:
        raw_text, usage = await llm.chat_stream_with_usage(
            user_prompt,
            on_chunk=_on_chunk,
            system_prompt=system_prompt,
            essential=True,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        reply_text = "".join(extracted_parts).strip() or raw_text.strip()
        filtered = _filter_outbound_reply(reply_text)
        no_leak = filtered == reply_text and "[persona_meta]" not in filtered and "[stat_value]" not in filtered
        return (
            bool(reply_text) and no_leak,
            no_leak,
            elapsed_ms,
            first_visible_ms,
            usage.prompt_tokens,
            usage.cached_tokens,
            usage.cost,
        )
    except Exception:
        return False, False, (time.perf_counter() - t0) * 1000.0, first_visible_ms, 0, 0, 0.0


async def _eval_chat_stream_suite(llm: LLMClient, prompts: PromptTemplates, repeats: int) -> SuiteSummary:
    system_prompt = prompts.render_system(
        "chat",
        name="结衣奈",
        personality="温柔细心、偶尔害羞、喜欢手冲咖啡和轻小说",
        backstory="在小镇咖啡店兼职的高中生。",
    )
    case_outcomes: list[list[bool]] = []
    latencies: list[float] = []
    ttfts: list[float] = []
    total_prompt = 0
    total_cached = 0
    warmed_prompt = 0
    warmed_cached = 0
    call_seq = 0
    total_cost = 0.0
    leak_free_hits = 0

    for msg in _CHAT_STREAM_CASES:
        user_prompt = prompts.render(
            "chat",
            name="结衣奈",
            world_time="2026-08-16T16:20:00+08:00",
            weather="sunny",
            location="cafe",
            energy=76,
            mood="calm",
            reflections="最近在练习新的手冲水温。",
            diary="昨天和林汐去书店逛了一圈。",
            person_memory="用户喜欢热乌龙茶。",
            recent_experiences="- 下午在咖啡店整理了货架。",
            recent_gossip="暂无",
            world_events="- 今晚神社有夏日祭风铃市集",
            current_plans="- 傍晚去神社散步",
            context_summary="和用户已经聊过几次，关系渐渐熟络。",
            group_context="（非群聊场景）",
            history="",
            user_message=msg,
        )
        runs: list[bool] = []
        for _ in range(repeats):
            call_seq += 1
            ok, no_leak, elapsed_ms, ttft_ms, p_tok, c_tok, cost = await _run_single_stream_turn(
                llm,
                user_prompt,
                system_prompt,
            )
            latencies.append(elapsed_ms)
            if ttft_ms is not None:
                ttfts.append(ttft_ms)
            total_prompt += p_tok
            total_cached += c_tok
            if call_seq > 1:
                warmed_prompt += p_tok
                warmed_cached += c_tok
            total_cost += cost
            if no_leak:
                leak_free_hits += 1
            runs.append(ok)
        case_outcomes.append(runs)

    total_runs = len(_CHAT_STREAM_CASES) * repeats
    passed_runs = sum(1 for rs in case_outcomes for ok in rs if ok)
    pass1, passk = _compute_pass_pow_k(case_outcomes)
    cache_pct = round(total_cached / total_prompt * 100.0, 2) if total_prompt > 0 else 0.0
    warmed_pct = round(warmed_cached / warmed_prompt * 100.0, 2) if warmed_prompt > 0 else 0.0
    cost_per_ok = round(total_cost / passed_runs, 6) if passed_runs > 0 else 0.0
    return SuiteSummary(
        suite="chat_stream_ttft",
        model=settings.model_chat,
        cases=len(_CHAT_STREAM_CASES),
        repeats=repeats,
        total_runs=total_runs,
        passed_runs=passed_runs,
        pass_at_1_pct=pass1,
        pass_pow_k_pct=passk,
        prompt_tokens=total_prompt,
        cached_tokens=total_cached,
        cache_hit_pct=cache_pct,
        warmed_cache_hit_pct=warmed_pct,
        total_cost_usd=round(total_cost, 6),
        cost_per_success_usd=cost_per_ok,
        latency_p50_ms=round(statistics.median(latencies), 1) if latencies else 0.0,
        latency_p95_ms=_percentile(latencies, 0.95),
        ttft_p50_ms=round(statistics.median(ttfts), 1) if ttfts else None,
        ttft_p95_ms=_percentile(ttfts, 0.95) if ttfts else None,
        extra_notes=f"流式正文无泄漏 {leak_free_hits}/{total_runs}",
    )


async def run_live_eval(
    *,
    repeats: int = 3,
    only: str = "all",
    mock: bool = False,
) -> dict[str, Any]:
    """执行真实（或 --mock 冒烟）LLM 端到端稳定性与 Prefix Cache 评测。"""
    prev_mock = settings.llm_mock_enabled
    if mock:
        settings.llm_mock_enabled = True

    prompts = PromptTemplates()
    llm = LLMClient()
    summaries: list[SuiteSummary] = []
    try:
        if only in ("all", "decision"):
            summaries.append(await _eval_decision_suite(llm, prompts, repeats))
        if only in ("all", "person_memory"):
            summaries.append(await _eval_person_memory_suite(llm, prompts, repeats))
        if only in ("all", "chat"):
            summaries.append(await _eval_chat_stream_suite(llm, prompts, repeats))
    finally:
        await llm.close()
        settings.llm_mock_enabled = prev_mock

    return {
        "timestamp": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "mode": "MOCK" if mock else "LIVE",
        "repeats": repeats,
        "base_url": settings.openai_base_url,
        "suites": [asdict(s) for s in summaries],
    }


def render_markdown(report: dict[str, Any]) -> str:
    """将评测结果渲染为结构化 Markdown 报告。"""
    k = report["repeats"]
    lines = [
        "# AI Town 真实 LLM 端到端稳定性与 Prefix Cache 实测报告",
        "",
        f"- **评测时间**: {report['timestamp']}",
        f"- **运行模式**: `{report['mode']}`（每用例重复 `k={k}` 次）",
        f"- **上游网关**: `{report['base_url']}`",
        "",
        (
            f"| 评测套件 | 模型 | pass@1 | pass^{k} | Prefix Cache（总/预热） "
            "| 单次成功成本 | 延迟 P50/P95 (ms) | TTFT P50/P95 (ms) | 备注 |"
        ),
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for s in report["suites"]:
        ttft_str = (
            f"{s['ttft_p50_ms']:.0f} / {s['ttft_p95_ms']:.0f}"
            if s["ttft_p50_ms"] is not None and s["ttft_p95_ms"] is not None
            else "—"
        )
        cache_str = (
            f"{s['cache_hit_pct']:.2f}% / {s['warmed_cache_hit_pct']:.2f}% ({s['cached_tokens']}/{s['prompt_tokens']})"
        )
        lines.append(
            f"| `{s['suite']}` | `{s['model']}` | {s['pass_at_1_pct']:.2f}% | {s['pass_pow_k_pct']:.2f}% "
            f"| {cache_str} | `${s['cost_per_success_usd']:.5f}` "
            f"| {s['latency_p50_ms']:.0f} / {s['latency_p95_ms']:.0f} | {ttft_str} | {s['extra_notes']} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Real LLM pass^k, Prefix Cache hit rate, and TTFT benchmark")
    parser.add_argument("--repeats", type=int, default=3, help="每个用例重复次数 k（默认 3，用于测 pass^3）")
    parser.add_argument(
        "--only",
        choices=("all", "decision", "person_memory", "chat"),
        default="all",
        help="仅跑指定套件",
    )
    parser.add_argument("--mock", action="store_true", help="强制开启 LLM_MOCK_ENABLED 做零费用管道冒烟验证")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式")
    parser.add_argument("--output", type=str, default="", help="将报告写入指定路径")
    args = parser.parse_args()

    if args.repeats < 1:
        sys.exit("--repeats 必须 >= 1")

    report = asyncio.run(run_live_eval(repeats=args.repeats, only=args.only, mock=args.mock))
    text = json.dumps(report, ensure_ascii=False, indent=2) if args.as_json else render_markdown(report)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"报告已写入: {out}")
    else:
        print(text)


if __name__ == "__main__":
    main()
