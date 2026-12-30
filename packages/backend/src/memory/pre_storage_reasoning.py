"""结构化事件分解与“预存储推理”（Pre-Storage Reasoning / EDU Compression）。

对高重要度事件（`importance >= settings.pre_storage_min_importance`，默认 7），
在记忆写入提交后以零主循环延迟的受管后台任务调用低价 `utility` 模型，将自然语言经历
拆解为原子结构化三元组（谁 / 在哪 / 做了什么 / 情绪变化 → `subject / predicate / content`）
并沉淀进双时态 `character_facts` 账本，把检索期推理成本前置到写入端，换取更低延迟的
对话与决策召回。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from structlog import get_logger

from src.config import settings
from src.memory.admission import TrustLevel
from src.memory.fact_ledger_service import CharacterFactService
from src.observability.metrics import PRE_STORAGE_EDU_TOTAL

logger = get_logger(__name__)

_MAX_EDU_UNITS_PER_EVENT = 3

_EDU_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "units": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "who": {"type": "string", "description": "事件主语（人物或地点，如「林汐」「咖啡店」）"},
                    "where": {"type": "string", "description": "发生地点（可选）"},
                    "predicate": {
                        "type": "string",
                        "description": "关系/事件标签（2-8 字，如「共同约定」「情绪触动」）",
                    },
                    "what": {"type": "string", "description": "精炼事实内容（不超过 60 字）"},
                    "emotion_shift": {
                        "type": "string",
                        "description": "情绪变化（如「感到温暖」「略显失落」，可为空）",
                    },
                },
                "required": ["who", "what"],
            },
        }
    },
    "required": ["units"],
}


class EventDecompositionUnit(BaseModel):
    """原子事件分解单元（EDU），映射至双时态 CharacterFact。"""

    model_config = ConfigDict(extra="ignore")

    subject: str = Field(..., min_length=1, max_length=80)
    predicate: str = Field(default="重要经历", min_length=1, max_length=60)
    content: str = Field(..., min_length=2, max_length=200)
    emotion_shift: str = Field(default="", max_length=40)


def build_edu_prompt(
    *,
    character_name: str,
    content: str,
    location: str | None = None,
    mood: str | None = None,
    nearby_names: list[str] | None = None,
    prompts: Any | None = None,
) -> str:
    """渲染面向低价 utility 模型的结构化事件分解（EDU）Prompt（外置模板 `pre_storage_edu`）。"""
    from src.runtime import get_prompts

    loc_text = location or "小镇"
    mood_text = mood or "平静"
    nearby_text = "、".join(nearby_names) if nearby_names else "无"
    tpl_mgr = prompts or get_prompts()
    if tpl_mgr is None:
        from src.llm.prompts import PromptTemplates

        tpl_mgr = PromptTemplates()
    return str(
        tpl_mgr.render(
            "pre_storage_edu",
            character_name=character_name,
            location=loc_text,
            mood=mood_text,
            nearby_names=nearby_text,
            content=content[:360],
        )
    )


def parse_edu_units(raw: str | dict[str, Any]) -> list[EventDecompositionUnit]:
    """容错解析 LLM 返回的结构化事件分解单元（兼容 JSON 围栏与 dict 输出）。"""
    parsed: Any
    if isinstance(raw, dict):
        parsed = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if text.startswith("```"):
            text = "\n".join(ln for ln in text.splitlines() if not ln.startswith("```")).strip()
        start, end = text.find("{"), text.rfind("}") + 1
        if start == -1 or end <= start:
            return []
        try:
            parsed = json.loads(text[start:end])
        except json.JSONDecodeError:
            return []
    else:
        return []

    if not isinstance(parsed, dict):
        return []
    raw_units = parsed.get("units") or parsed.get("facts") or []
    if not isinstance(raw_units, list):
        return []

    units: list[EventDecompositionUnit] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_units:
        if len(units) >= _MAX_EDU_UNITS_PER_EVENT:
            break
        if not isinstance(item, dict):
            continue
        who = str(item.get("who") or item.get("subject") or "").strip()[:80]
        what = str(item.get("what") or item.get("content") or "").strip()[:140]
        if not who or len(what) < 2:
            continue
        where = str(item.get("where") or "").strip()[:30]
        pred = str(item.get("predicate") or "重要经历").strip()[:60] or "重要经历"
        emo = str(item.get("emotion_shift") or "").strip()[:40]

        parts = [f"在{where}" if (where and where not in what) else "", what]
        body = "".join(p for p in parts if p)
        if emo and emo not in body:
            body = f"{body}（情绪：{emo}）"
        body = body[:200]

        dedup_key = (who, pred)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        units.append(EventDecompositionUnit(subject=who, predicate=pred, content=body, emotion_shift=emo))
    return units


async def decompose_and_store_high_importance_event(
    *,
    session_factory: Any,
    llm: Any,
    character_id: UUID,
    character_name: str,
    content: str,
    importance: int,
    location: str | None = None,
    mood: str | None = None,
    nearby_characters: list[dict[str, Any]] | None = None,
    prompts: Any | None = None,
) -> int:
    """对高重要度事件执行事务外 EDU 抽取并短会话写入双时态 `character_facts` 账本。"""
    if not settings.pre_storage_reasoning_enabled:
        return 0
    if importance < settings.pre_storage_min_importance:
        return 0
    if llm is None or not (content or "").strip():
        PRE_STORAGE_EDU_TOTAL.labels(status="skipped").inc()
        return 0

    nearby_list = nearby_characters or []
    nearby_names = [str(n["name"]) for n in nearby_list if n.get("name")]
    name_to_id: dict[str, UUID] = {}
    for n in nearby_list:
        n_name = str(n.get("name") or "").strip()
        n_id = n.get("id")
        if n_name and n_id:
            try:
                name_to_id[n_name] = n_id if isinstance(n_id, UUID) else UUID(str(n_id))
            except (ValueError, TypeError):
                continue

    prompt = build_edu_prompt(
        character_name=character_name,
        content=content,
        location=location,
        mood=mood,
        nearby_names=nearby_names,
        prompts=prompts,
    )

    # 阶段一（事务外）：低价 utility 模型抽取结构化 EDU 三元组，零数据库连接占用
    try:
        if hasattr(llm, "structured_output"):
            try:
                raw_out: Any = await llm.structured_output(prompt, _EDU_JSON_SCHEMA, model="utility")
            except TypeError:
                raw_out = await llm.structured_output(prompt, _EDU_JSON_SCHEMA)
        elif hasattr(llm, "chat"):
            try:
                raw_out = await llm.chat(prompt, model="utility")
            except TypeError:
                raw_out = await llm.chat(prompt)
        else:
            PRE_STORAGE_EDU_TOTAL.labels(status="skipped").inc()
            return 0
    except Exception as exc:
        PRE_STORAGE_EDU_TOTAL.labels(status="failed").inc()
        logger.warning("pre_storage_edu_llm_failed", character_id=str(character_id), error=str(exc))
        return 0

    units = parse_edu_units(raw_out)
    if not units:
        PRE_STORAGE_EDU_TOTAL.labels(status="skipped").inc()
        return 0

    # 阶段二（短会话）：落库双时态 character_facts，若主语命中同场角色则绑定 source_character_id 供轻图跳边召回
    stored = 0
    try:
        async with session_factory() as session:
            fact_svc = CharacterFactService(session)
            for unit in units:
                src_id = name_to_id.get(unit.subject)
                saved = await fact_svc.upsert_fact(
                    character_id,
                    subject=unit.subject,
                    predicate=unit.predicate,
                    content=unit.content,
                    trust_level=TrustLevel.AGENT_OBSERVED.value,
                    source_character_id=src_id,
                )
                if saved is not None:
                    stored += 1
    except Exception as exc:
        PRE_STORAGE_EDU_TOTAL.labels(status="failed").inc()
        logger.warning("pre_storage_edu_persist_failed", character_id=str(character_id), error=str(exc))
        return 0

    PRE_STORAGE_EDU_TOTAL.labels(status="extracted" if stored > 0 else "skipped").inc()
    logger.info(
        "pre_storage_edu_extracted",
        character_id=str(character_id),
        importance=importance,
        stored=stored,
    )
    return stored


def schedule_pre_storage_reasoning(
    *,
    session_factory: Any,
    llm: Any,
    character_id: UUID,
    character_name: str,
    content: str,
    importance: int,
    location: str | None = None,
    mood: str | None = None,
    nearby_characters: list[dict[str, Any]] | None = None,
    prompts: Any | None = None,
) -> asyncio.Task[Any] | None:
    """异步调度高重要度事件的结构化 EDU 分解，零主循环阻塞。"""
    if not settings.pre_storage_reasoning_enabled or importance < settings.pre_storage_min_importance or llm is None:
        return None
    from src.core.background import spawn_background

    nearby_snapshot = [
        {"id": str(n.get("id") or ""), "name": str(n.get("name") or "")} for n in (nearby_characters or ())
    ]
    return spawn_background(
        decompose_and_store_high_importance_event(
            session_factory=session_factory,
            llm=llm,
            character_id=character_id,
            character_name=character_name,
            content=content,
            importance=importance,
            location=location,
            mood=mood,
            nearby_characters=nearby_snapshot,
            prompts=prompts,
        ),
        name=f"pre_storage_edu:{character_id}",
    )
