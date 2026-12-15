# RFC-0003: 双时态记忆治理、准入纵深防线、双档位成本优化与连续情绪/非对称关系演进

- **状态**: Implemented（Phase 1 已落盘） / Planned（Phase 2 见 RFC-0004）
- **作者**: AI Town Engineering
- **日期**: 2026-12-15
- **关联文档**: [RFC-0001](0001-event-driven-actor-architecture.md) · [RFC-0002](0002-architecture-closure-and-flagship-polish.md)

---

## 1. 背景与目标

RFC-0001 与 RFC-0002 已完成四平面解耦（PG 18 单一真相源 + Transactional Outbox、Redis 热缓存与原子控流、Virtual Actor 分片 + System 1/2 双系统、原生 `AsyncOpenAI` 流式网关与 2D 小镇实时画布）。在此基盘之上，面向长期陪伴一致性、抗记忆投毒安全、个人自托管成本控制与群体涌现真实感，本 RFC 推进四项高 ROI 演进：

1. **双时态 Person Memory 冲突失效（Bi-Temporal Memory）**：在现有 PostgreSQL 表结构上零新增中间件实现 `valid_from` / `invalidated_at` / `superseded_by` 双时态账本，消除“旧偏好覆盖新偏好”的自相矛盾。
2. **记忆准入控制与来源信任分级（Memory Admission Control）**：在 `MemoryEpisode` 与 `PersonMemoryEntry` 落库前执行写前注入拦截，按 `trust_level` 区分来源可信度，并引入 `access_count` / `last_accessed_at` 支持高频记忆抗衰减。
3. **双档位模型路由（`MODEL_UTILITY`）与空闲自动降频（`IDLE_AUTOPAUSE_MINUTES`）**：将后台结构化轻量任务可选分流至低价快模型；无人在线超过阈值后自动切入 Eco 降频模式，用户回归瞬间唤醒。
4. **连续情绪向量（Valence-Arousal）与非对称关系演化**：用纯确定性二维情绪动力学为角色引入情绪惯性与自然回落（零额外 LLM 调用）；将 `chat_quality` 与 `RelationGraph` 升级为支持 `delta_ab`/`delta_ba` 与独立 `notes_ab`/`notes_ba` 的非对称关系更新。

---

## 2. 核心设计

### 2.1 数据库迁移（`0027_cognitive_memory_v3.py`）
- `person_memory_entries`：新增 `valid_from`、`invalidated_at`、`superseded_by`、`trust_level`，新增部分索引 `idx_pmem_entries_valid (character_id, user_id, created_at) WHERE compacted = FALSE AND invalidated_at IS NULL`。
- `memory_episodes`：父表新增 `trust_level`（默认 `'agent_observed'`）、`access_count`（默认 `0`）、`last_accessed_at`，自动传播至全部 16 个 HASH 子分区。
- `character_states`：新增 `mood_valence`（默认 `0.0`）与 `mood_arousal`（默认 `0.35`）。

### 2.2 记忆准入闸门（`src/memory/admission.py`）
- `TrustLevel`：`system_verified` / `agent_observed` / `user_claimed` / `gossip_hearsay`。
- 所有待落库记忆经 `admit_memory_text` 检测延迟提示注入并剥离内部定界符标签，阻断通过长期记忆或传闻绕过入站防护的间接注入路径；拦截次数上报 `ai_town_memory_admission_rejected_total`。

### 2.3 双档位模型路由与空闲 Eco 模式
- `Settings.model_utility` 默认为空字符串（无缝回退 `model_chat`）；非空时 `LLMClient` 独立维护 `_utility_pool`，`memory_score`、`person_memory`、`person_memory_compact`、`memory_compress`、`chat_quality`、`group_reply`、`daily_plan` 自动走 `model="utility"`。
- `src/core/idle_monitor.py` 在 Web/WS/OneBot 交互时以 10 秒节流刷新 Redis 键 `town:last_human_activity_ts`；`character_tick_loop` 在满足 `idle_autopause_minutes > 0` 且无活跃 WS 连接且超阈值时按 `idle_eco_multiplier` 降频并更新 `ai_town_town_idle_mode` 指标。

### 2.4 连续情绪与非对称关系
- `src/core/character/emotion.py` 实现 Russell 二维情绪环（`valence ∈ [-1, 1]`、`arousal ∈ [0, 1]`），结合性格基线、生理状态、动作类型与关系增量平滑演化并映射回标准离散 `mood` 标签。
- `RelationGraph.update_on_interaction` 保留原有对称调用兼容性，新增关键字参数 `delta_ab` / `delta_ba` / `notes_ab` / `notes_ba`，`chat_quality.yaml` 与 `SocialMixin._assess_chat_delta` 单次结构化调用即可产出非对称评价与关系印象笔记。

---

## 3. 演进路线（RFC-0004 预告）
- 2D 地图时间轴回放（`GET /api/v1/town/replay` + 前端时间轴播放器）
- 声明式 World Pack（`configs/actions.yaml` + 世界模组目录规范）
- 行为与长程记忆评测套件（`scripts/eval_behavior.py`）
- 可插拔 TTS 适配器（接通已有 `voice_preset`）与标准化 A2A Agent Card（`GET /.well-known/agent.json`）
