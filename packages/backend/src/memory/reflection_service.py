"""反思服务 - 从记忆片段提炼高层认知（两层）

- tier=1 批次主题反思：未反思记忆达到阈值后触发；LLM 对编号记忆做主题归纳，
  每个主题一条 Reflection，来源只挂载支撑该主题的记忆（grounding 精确化）
- tier=2 跨期元反思：累计反思足够多且近期无元反思时触发，
  对既有反思再做归纳，沉淀长期倾向与价值观（跨期主题归纳）
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from structlog import get_logger

from src.config import settings
from src.db.models import Reflection, ReflectionSource
from src.db.repositories import MemoryRepository, ReflectionRepository
from src.llm import LLMClient
from src.observability.metrics import MEMORY_REFLECTION_RATE

logger = get_logger(__name__)


class ReflectionService:
    """反思服务（批次主题反思 + 跨期元反思）。"""

    @property
    def REFLECTION_THRESHOLD(self) -> int:
        return settings.reflection_threshold

    @property
    def REFLECTION_POOL_SIZE(self) -> int:
        return settings.reflection_pool_size

    @property
    def META_REFLECTION_MIN_TOTAL(self) -> int:
        return settings.meta_reflection_min_total

    @property
    def META_REFLECTION_COOLDOWN_DAYS(self) -> int:
        return settings.meta_reflection_cooldown_days

    @property
    def META_SOURCE_LIMIT(self) -> int:
        return settings.meta_source_limit

    def __init__(
        self,
        llm: LLMClient,
        mem_repo: MemoryRepository,
        ref_repo: ReflectionRepository,
        prompts: Any | None = None,
        redis: Any | None = None,
    ):
        self.llm = llm
        self.mem_repo = mem_repo
        self.ref_repo = ref_repo
        self._prompts = prompts
        self._redis = redis

    async def check_and_reflect_if_major(self, character_id: UUID, importance: int) -> bool:
        """重大事件即时反思：单条记忆达到阈值且在冷却期外时直接触发批次反思。"""
        if importance < settings.reflection_major_importance or self._redis is None:
            return False
        cooldown_key = f"char:{character_id}:reflect:major"
        try:
            if await self._redis.get(cooldown_key) is not None:
                return False
        except Exception as exc:
            logger.warning("reflection_major_cooldown_read_failed", character_id=str(character_id), error=str(exc))
            return False
        reflection = await self._do_reflection(character_id)
        if reflection is not None:
            try:
                await self._redis.set(cooldown_key, "1", ex=settings.reflection_major_cooldown_seconds)
            except Exception as exc:
                logger.warning("reflection_major_cooldown_set_failed", character_id=str(character_id), error=str(exc))
            logger.info(
                "reflection_major_triggered",
                character_id=str(character_id),
                importance=importance,
            )
            return True
        return False

    async def check_and_reflect(self, character_id: UUID) -> Reflection | None:
        """检查是否需要批次反思，如需要则执行；随后尝试元反思

        Returns:
            本次产生的最后一条 Reflection（可能是 tier=1 或 tier=2），否则 None
        """
        count = await self.mem_repo.count_unreflected(character_id)
        MEMORY_REFLECTION_RATE.set(float(count))
        if count < self.REFLECTION_THRESHOLD:
            return None

        reflection = await self._do_reflection(character_id)

        # 批次完成后尝试元反思（失败不影响主流程）
        try:
            await self._maybe_meta_reflect(character_id)
        except Exception as e:
            logger.warning("meta_reflection_failed", character_id=str(character_id), error=str(e))

        if reflection is not None:
            logger.info(
                "reflection_completed",
                character_id=str(character_id),
                episode_count=count,
            )
        return reflection

    async def _do_reflection(self, character_id: UUID) -> Reflection | None:
        """批次主题反思：编号记忆 -> 多主题 -> 每主题一条 Reflection"""
        episodes = await self.mem_repo.fetch_unreflected(character_id, limit=self.REFLECTION_POOL_SIZE)
        if not episodes:
            return None

        memories_text = "\n".join(
            f"[{idx}] [{e.timestamp:%m-%d %H:%M}] {e.content}" for idx, e in enumerate(episodes, start=1)
        )

        prompts = self._prompts or self._load_prompts(character_id)
        if prompts is None:
            return None
        prompt = prompts.render("reflection", memories_text=memories_text)

        result = await self.llm.structured_output(
            prompt,
            schema={
                "type": "object",
                "properties": {
                    "reflections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "summary": {"type": "string"},
                                "detail": {"type": "string"},
                                "memory_ids": {"type": "array", "items": {"type": "integer"}},
                            },
                        },
                    }
                },
            },
        )
        themes = self._parse_themes(result, total=len(episodes))
        if not themes:
            # LLM 未给出可用主题映射时退化为单条汇总，来源挂全部记忆（不丢 grounding）
            themes = [
                {
                    "summary": "近期经历小结",
                    "detail": "\n".join(e.content for e in episodes[:10]),
                    "memory_ids": list(range(1, len(episodes) + 1)),
                }
            ]

        saved: Reflection | None = None
        produced = 0
        for theme in themes:
            # 重要性按支撑记忆占比推导——覆盖池内过半记忆的主题
            # 属稳定认知（8-9 分），零星单条支撑的观察降为低档（3-4 分）
            support_count = len(theme["memory_ids"])
            derived_importance = max(3, min(9, 3 + round(support_count * 6 / max(len(episodes), 1))))
            content = f"{theme['summary']}：{theme['detail']}"
            embedding = await self._embed_content(character_id, content)
            # 写前近重复拦截——同一主题跨批次被再次归纳时不再无限累积新行；
            # embedding 缺失（embed 失败降级）时跳过去重而非阻塞插入
            if embedding is not None and await self.ref_repo.find_paraphrase_duplicate(character_id, embedding):
                logger.info(
                    "reflection_duplicate_skipped",
                    character_id=str(character_id),
                    content_preview=content[:80],
                )
                continue
            stored = await self.ref_repo.add(
                Reflection(
                    character_id=character_id,
                    content=content,
                    tier=1,
                    importance=derived_importance,
                    embedding=embedding,
                )
            )
            produced += 1
            saved = stored
            for memory_id in theme["memory_ids"]:
                episode = episodes[memory_id - 1]
                self.ref_repo.session.add(
                    ReflectionSource(
                        reflection_id=stored.id,
                        memory_id=episode.id,
                        memory_character_id=episode.character_id,
                    )
                )
        await self.ref_repo.session.flush()

        ep_ids = [e.id for e in episodes]
        try:
            await self.mem_repo.mark_reflected(ep_ids, character_id=character_id)
        except TypeError:
            await self.mem_repo.mark_reflected(ep_ids)
        logger.info(
            "thematic_reflection_completed",
            character_id=str(character_id),
            themes=produced,
            episodes=len(episodes),
        )
        return saved

    async def _maybe_meta_reflect(self, character_id: UUID) -> Reflection | None:
        """跨期元反思：累计反思足够多、且冷却期内没有元反思时，对既有反思再归纳"""
        now = datetime.now(UTC)
        cooldown_start = now - timedelta(days=self.META_REFLECTION_COOLDOWN_DAYS)
        recent_meta = await self.ref_repo.count_recent(character_id, since=cooldown_start, tier=2)
        if recent_meta > 0:
            return None
        total = await self.ref_repo.count_recent(character_id, since=now - timedelta(days=365), tier=None)
        if total < self.META_REFLECTION_MIN_TOTAL:
            return None

        contents = await self.ref_repo.get_recent_with_ids(character_id, limit=self.META_SOURCE_LIMIT, max_tier=1)
        if len(contents) < 3:
            return None

        prompts = self._prompts or self._load_prompts(character_id)
        if prompts is None:
            return None
        prompt = prompts.render(
            "reflection_meta",
            reflections_text="\n".join(f"- {c}" for _rid, c in contents),
        )

        result = await self.llm.structured_output(
            prompt,
            schema={
                "type": "object",
                "properties": {
                    "metas": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "meta_summary": {"type": "string"},
                                "meta_detail": {"type": "string"},
                                "evolved_trait": {"type": "string"},
                            },
                        },
                    }
                },
            },
        )
        raw_metas = result.get("metas") if isinstance(result, dict) else None
        metas = [
            m
            for m in (raw_metas if isinstance(raw_metas, list) else [])
            if isinstance(m, dict) and isinstance(m.get("meta_summary"), str) and m["meta_summary"].strip()
        ]
        if not metas:
            return None

        saved: Reflection | None = None
        # 元反思回挂全部来源 tier-1 的 ID——reflections.source_reflection_ids
        # 是元认知溯源的唯一通道（reflection_sources 外键只覆盖 memory_episodes）
        source_ids = [rid for rid, _content in contents]
        evolved_traits: list[str] = []
        for meta in metas:
            detail = meta.get("meta_detail") or ""
            content_text = f"[长期倾向] {meta['meta_summary']}：{detail}".strip()
            embedding = await self._embed_content(character_id, content_text)
            reflection = Reflection(
                character_id=character_id,
                content=content_text,
                tier=2,
                importance=8,
                embedding=embedding,
                source_reflection_ids=[str(sid) for sid in source_ids],
            )
            saved = await self.ref_repo.add(reflection)
            raw_trait = meta.get("evolved_trait")
            if isinstance(raw_trait, str) and raw_trait.strip():
                evolved_traits.append(raw_trait.strip()[:32])

        if evolved_traits:
            await self._record_evolved_traits(character_id, evolved_traits)

        logger.info("meta_reflection_completed", character_id=str(character_id), metas=len(metas))
        return saved

    async def _record_evolved_traits(self, character_id: UUID, new_traits: list[str], *, max_traits: int = 3) -> None:
        """慢变量人格成长：在 characters.traits['evolved_traits'] 沉淀有界成长印记，不改动核心 personality。"""
        session = getattr(self.ref_repo, "session", None)
        if session is None or not hasattr(session, "get"):
            return
        try:
            from src.db.models import Character

            char = await session.get(Character, character_id)
            if char is None:
                return
            traits = dict(char.traits or {})
            existing = [
                str(t).strip() for t in (traits.get("evolved_traits") or []) if isinstance(t, str) and t.strip()
            ]
            merged = list(existing)
            for item in new_traits:
                if item not in merged:
                    merged.append(item)
            traits["evolved_traits"] = merged[-max_traits:]
            char.traits = traits
            await session.flush()
            logger.info(
                "character_evolved_traits_updated",
                character_id=str(character_id),
                evolved_traits=traits["evolved_traits"],
            )
        except Exception as exc:
            logger.warning("character_evolved_traits_update_failed", character_id=str(character_id), error=str(exc))

    async def _embed_content(self, character_id: UUID, content: str) -> list[float] | None:
        """即时生成语义向量（与 EmbeddingWorker 同一 llm.embed 路径），失败返回 None

        失败降级：embedding 留 None，search_semantic 自动跳过该行，
        检索回退 recency——反思低频，不值得像记忆 worker 那样建重试队列。
        """
        try:
            return await self.llm.embed(content)
        except Exception as e:
            logger.warning(
                "reflection_embedding_failed",
                character_id=str(character_id),
                error=str(e),
            )
            return None

    def _parse_themes(self, result: dict[str, Any], total: int) -> list[dict[str, Any]]:
        """解析主题输出：过滤非法条目，memory_ids 收敛到 [1, total] 且去重"""
        themes: list[dict[str, Any]] = []
        seen_summaries: set[str] = set()
        raw_reflections = result.get("reflections") if isinstance(result, dict) else None
        for item in raw_reflections if isinstance(raw_reflections, list) else []:
            if not isinstance(item, dict):
                continue
            summary = item.get("summary")
            detail = item.get("detail")
            if not isinstance(summary, str) or not summary.strip():
                continue
            if summary.strip() in seen_summaries:
                continue
            raw_ids = item.get("memory_ids")
            ids: list[int] = []
            if isinstance(raw_ids, list):
                for raw in raw_ids:
                    if isinstance(raw, int) and not isinstance(raw, bool) and 1 <= raw <= total and raw not in ids:
                        ids.append(raw)
            detail_text = detail.strip() if isinstance(detail, str) else ""
            themes.append({"summary": summary.strip(), "detail": detail_text, "memory_ids": ids})
            seen_summaries.add(summary.strip())
        return themes

    def _load_prompts(self, character_id: UUID) -> Any | None:
        from src.runtime import get_prompts

        prompts = get_prompts()
        if not prompts:
            logger.warning("reflection_prompts_unavailable", character_id=str(character_id))
        return prompts

    @classmethod
    async def run_reflection_short_txn(
        cls,
        *,
        session_factory: Any,
        llm: LLMClient,
        character_id: UUID,
        major_importance: int | None = None,
        prompts: Any | None = None,
        redis: Any | None = None,
    ) -> Reflection | None:
        """短事务编排反思（读快照 → 事务外 LLM 与 Embedding → 短会话写库），彻底消除长连接占用。"""
        # 1. 重大事件冷却判定（无需持 DB 连接）
        should_major = False
        cooldown_key = f"char:{character_id}:reflect:major"
        if (
            major_importance is not None
            and major_importance >= settings.reflection_major_importance
            and redis is not None
        ):
            try:
                if await redis.get(cooldown_key) is None:
                    should_major = True
            except Exception as exc:
                logger.warning("reflection_major_cooldown_read_failed", character_id=str(character_id), error=str(exc))

        # 2. 短会话读取未反思计数与候选快照后立即释放 DB 连接
        ep_snapshots: list[tuple[UUID, UUID, datetime, str]] = []
        async with session_factory() as read_session:
            mem_repo = MemoryRepository(read_session)
            count = await mem_repo.count_unreflected(character_id)
            MEMORY_REFLECTION_RATE.set(float(count))
            if should_major or count >= settings.reflection_threshold:
                episodes = await mem_repo.fetch_unreflected(character_id, limit=settings.reflection_pool_size)
                ep_snapshots = [(e.id, e.character_id, e.timestamp, e.content) for e in episodes]

        if not ep_snapshots:
            return None

        # 3. 事务外：LLM 主题归纳与 Embedding（零 DB 连接占用）
        helper = cls(llm, MemoryRepository(None), ReflectionRepository(None), prompts=prompts, redis=redis)  # type: ignore[arg-type]
        resolved_prompts = prompts or helper._load_prompts(character_id)
        if resolved_prompts is None:
            return None

        memories_text = "\n".join(
            f"[{idx}] [{ts:%m-%d %H:%M}] {content}" for idx, (_eid, _cid, ts, content) in enumerate(ep_snapshots, 1)
        )
        prompt = resolved_prompts.render("reflection", memories_text=memories_text)
        result = await llm.structured_output(
            prompt,
            schema={
                "type": "object",
                "properties": {
                    "reflections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "summary": {"type": "string"},
                                "detail": {"type": "string"},
                                "memory_ids": {"type": "array", "items": {"type": "integer"}},
                            },
                        },
                    }
                },
            },
        )
        themes = helper._parse_themes(result, total=len(ep_snapshots))
        if not themes:
            themes = [
                {
                    "summary": "近期经历小结",
                    "detail": "\n".join(content for _eid, _cid, _ts, content in ep_snapshots[:10]),
                    "memory_ids": list(range(1, len(ep_snapshots) + 1)),
                }
            ]

        prepared_themes: list[tuple[str, int, list[float] | None, list[int]]] = []
        for theme in themes:
            support_count = len(theme["memory_ids"])
            derived_importance = max(3, min(9, 3 + round(support_count * 6 / max(len(ep_snapshots), 1))))
            content = f"{theme['summary']}：{theme['detail']}"
            embedding = await helper._embed_content(character_id, content)
            prepared_themes.append((content, derived_importance, embedding, theme["memory_ids"]))

        # 4. 短会话原子写入批次反思与来源映射，并标记已反思
        saved: Reflection | None = None
        produced = 0
        async with session_factory() as write_session:
            mem_repo = MemoryRepository(write_session)
            ref_repo = ReflectionRepository(write_session)
            for content, derived_importance, embedding, mem_ids in prepared_themes:
                if embedding is not None and await ref_repo.find_paraphrase_duplicate(character_id, embedding):
                    logger.info(
                        "reflection_duplicate_skipped",
                        character_id=str(character_id),
                        content_preview=content[:80],
                    )
                    continue
                stored = await ref_repo.add(
                    Reflection(
                        character_id=character_id,
                        content=content,
                        tier=1,
                        importance=derived_importance,
                        embedding=embedding,
                    )
                )
                produced += 1
                saved = stored
                for memory_idx in mem_ids:
                    ep_id, ep_char_id, _ts, _c = ep_snapshots[memory_idx - 1]
                    write_session.add(
                        ReflectionSource(
                            reflection_id=stored.id,
                            memory_id=ep_id,
                            memory_character_id=ep_char_id,
                        )
                    )
            await write_session.flush()
            snap_ids = [eid for eid, _cid, _ts, _c in ep_snapshots]
            try:
                await mem_repo.mark_reflected(snap_ids, character_id=character_id)
            except TypeError:
                await mem_repo.mark_reflected(snap_ids)

        if should_major and saved is not None and redis is not None:
            try:
                await redis.set(cooldown_key, "1", ex=settings.reflection_major_cooldown_seconds)
            except Exception as exc:
                logger.warning("reflection_major_cooldown_set_failed", character_id=str(character_id), error=str(exc))
            logger.info("reflection_major_triggered", character_id=str(character_id), importance=major_importance)

        logger.info(
            "thematic_reflection_completed",
            character_id=str(character_id),
            themes=produced,
            episodes=len(ep_snapshots),
        )

        # 5. 跨期元反思同样按「短会话读 → 事务外 LLM/Embed → 短会话写」执行
        try:
            meta_saved = await cls._run_meta_reflection_short_txn(
                session_factory=session_factory,
                llm=llm,
                character_id=character_id,
                prompts=resolved_prompts,
            )
            if meta_saved is not None:
                saved = meta_saved
        except Exception as e:
            logger.warning("meta_reflection_failed", character_id=str(character_id), error=str(e))

        return saved

    @classmethod
    async def _run_meta_reflection_short_txn(
        cls,
        *,
        session_factory: Any,
        llm: LLMClient,
        character_id: UUID,
        prompts: Any,
    ) -> Reflection | None:
        now = datetime.now(UTC)
        cooldown_start = now - timedelta(days=settings.meta_reflection_cooldown_days)
        async with session_factory() as read_session:
            ref_repo = ReflectionRepository(read_session)
            if await ref_repo.count_recent(character_id, since=cooldown_start, tier=2) > 0:
                return None
            if await ref_repo.count_recent(character_id, since=now - timedelta(days=365), tier=None) < (
                settings.meta_reflection_min_total
            ):
                return None
            contents = await ref_repo.get_recent_with_ids(character_id, limit=settings.meta_source_limit, max_tier=1)
        if len(contents) < 3:
            return None

        prompt = prompts.render(
            "reflection_meta",
            reflections_text="\n".join(f"- {c}" for _rid, c in contents),
        )
        result = await llm.structured_output(
            prompt,
            schema={
                "type": "object",
                "properties": {
                    "metas": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "meta_summary": {"type": "string"},
                                "meta_detail": {"type": "string"},
                                "evolved_trait": {"type": "string"},
                            },
                        },
                    }
                },
            },
        )
        raw_metas = result.get("metas") if isinstance(result, dict) else None
        metas = [
            m
            for m in (raw_metas if isinstance(raw_metas, list) else [])
            if isinstance(m, dict) and isinstance(m.get("meta_summary"), str) and m["meta_summary"].strip()
        ]
        if not metas:
            return None

        helper = cls(llm, MemoryRepository(None), ReflectionRepository(None), prompts=prompts)  # type: ignore[arg-type]
        source_ids = [str(rid) for rid, _content in contents]
        prepared_metas: list[tuple[str, list[float] | None, str | None]] = []
        for meta in metas:
            detail = meta.get("meta_detail") or ""
            text_content = f"[长期倾向] {meta['meta_summary']}：{detail}".strip()
            emb = await helper._embed_content(character_id, text_content)
            raw_trait = meta.get("evolved_trait")
            trait = raw_trait.strip()[:32] if isinstance(raw_trait, str) and raw_trait.strip() else None
            prepared_metas.append((text_content, emb, trait))

        saved: Reflection | None = None
        evolved_traits: list[str] = []
        async with session_factory() as write_session:
            ref_repo = ReflectionRepository(write_session)
            svc = cls(llm, MemoryRepository(write_session), ref_repo, prompts=prompts)
            for text_content, emb, trait in prepared_metas:
                reflection = Reflection(
                    character_id=character_id,
                    content=text_content,
                    tier=2,
                    importance=8,
                    embedding=emb,
                    source_reflection_ids=source_ids,
                )
                saved = await ref_repo.add(reflection)
                if trait:
                    evolved_traits.append(trait)
            if evolved_traits:
                await svc._record_evolved_traits(character_id, evolved_traits)

        logger.info("meta_reflection_completed", character_id=str(character_id), metas=len(prepared_metas))
        return saved
