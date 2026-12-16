# RFC-0005: 陪伴安全纵深防线、用户可控双时态记忆、远方笔友因果介入与零门槛体验升级

- **状态**: Accepted / Implementing
- **作者**: AI Town Engineering
- **日期**: 2026-12-15
- **关联文档**: [RFC-0001](0001-event-driven-actor-architecture.md) · [RFC-0002](0002-architecture-closure-and-flagship-polish.md) · [RFC-0003](0003-cognitive-memory-and-efficiency-v3.md) · [RFC-0004](0004-world-pack-replay-and-open-interop.md)

---

## 1. 背景与问题陈述

在完成四平面架构解耦（RFC-0001/0002）、双时态记忆治理与情绪动力学（RFC-0003）以及声明式 World Pack / 时间轴回放 / A2A 与 TTS 互操作（RFC-0004）后，深度代码复审与产品层反思暴露出以下必须闭环解决的工程与产品短板：

1. **跨模块边界与数据一致性隐患（已同步修复，需补齐回归测试）**
   - `MemoryRepository.search_hybrid` 写引用计数未走 `SAVEPOINT`，失败可能毒化外层 PG 事务；
   - `run_cognition_retention_cycle` 遗漏清理双时态失效条目（`invalidated_at IS NOT NULL`）；
   - `get_town_replay` 长窗口 `ASC LIMIT` 会截断最新数据，且 `build_replay_frames` 先截断再前向填充会导致静置角色消失；
   - 拆分部署下 `/ws/dashboard` 与 `/town/map` 未刷新人类活跃戳，可能误触发 Eco 休眠；
   - `reconcile.py` 未覆盖 `mood_valence` / `mood_arousal`；`social.py` 错将发起方情绪写入对方记忆；`RetrievalService.search_with_vec` 缺少延迟埋点；`/.well-known/agent.json` 缺少限流。
2. **产品与安全伦理层 6 大短板**
   - **危机安全盲区**：`chat.yaml` 要求“避免暴露 AI”却缺少心理危机熔断例外，面临严重情绪危机倾诉时可能因硬演人设产生安全风险；
   - **记忆不可控**：普通用户无法查看或让角色“忘掉”记错的 `PersonMemoryEntry` 事实；
   - **主动分享打扰失控**：缺少用户侧免打扰时段（Quiet Hours）、按角色静音及连续忽略后的自适应退避；
   - **时空错位与日常同质化**：仅支持 20× 加速时钟（与个人现实作息脱节），且全年仅 3 个固定节日，长期运行后角色行为趋同；
   - **人类缺乏世界因果介入**：用户只能隔屏发消息，无法向角色寄送物品或向小镇发布公告引发群体涌现；
   - **首次体验门槛高**：缺少一键零配置 Demo 编排、语音输入（STT）及更偏陪伴体验的首页入口。

---

## 2. 详细架构与功能设计

### 2.1 危机安全闸门（`src/security/crisis_guard.py` + `messaging/service.py`）
- 新增纯确定性零延迟检测器 `CrisisGuard.check_crisis(text)`，识别明确的自伤、自杀及极端生命危机表达（避免误杀正常倾诉与日常讨论）。
- 在 `MessageService.handle_user_message` 入口紧跟 `PromptGuard` 执行：
  - 命中时**跳过角色扮演 LLM 与 PersonMemory 抽取**，返回克制温暖的关怀文案与权威心理援助热线（中国 12356 / 希望 24 热线 400-161-9995 / 国际 findahelpline.com），以 `sender="system"` 落库避免污染角色上下文；
  - 同步更新 `configs/prompts/chat.yaml` 的 `[安全底线]` 明确生命安全优先于角色扮演；
  - 同步扩展 `scripts/eval_behavior.py` 纳入危机拦截与正常倾诉零误杀评测项。

### 2.2 用户可控双时态记忆（`memory/person_memory_service.py` + `api/memory.py` + `UserMemoryDrawer.tsx`）
- 复用 RFC-0003 已落地的 `person_memory_entries.invalidated_at` 字段，零表结构变更：
  - `PersonMemoryService.list_active_entries(character_id, user_id, limit=50)` 返回有效未压缩事实条目；
  - `PersonMemoryService.invalidate_entry(character_id, user_id, entry_id)` 严格校验归属后置 `invalidated_at = now()`；
  - 新增 `GET /api/v1/characters/{character_id}/person-memory/entries` 与 `DELETE /api/v1/characters/{character_id}/person-memory/entries/{entry_id}`（均走 `assert_owner_or_privileged`）；
  - 前端聊天页挂载 `UserMemoryDrawer`，用户可随时查看“TA 对你的记忆”并一键“忘掉这条”。

### 2.3 用户侧免打扰与自适应防打扰退避（`messaging/share_preferences.py` + `proactive_sharing.py`）
- Redis 持久化每用户分享偏好 `user:share_prefs:{user_id}`：
  - `quiet_hours_enabled`、`quiet_start_hour`（0–23，默认 23）、`quiet_end_hour`（0–23，默认 8，支持跨午夜）、`muted_characters`、`adaptive_backoff_enabled`（默认 `True`）；
- 记录连续忽略计数 `user:share_ignored:{user_id}:{character_id}`：
  - 每次向用户投递主动分享后递增，连续忽略达到 `SHARE_ADAPTIVE_MAX_IGNORED`（默认 3）后自动暂停该角色向该用户的主动分享；
  - 用户再次向该角色发送任意消息时立即清零恢复。
- 新增 `GET /api/v1/notifications/preferences` 与 `PUT /api/v1/notifications/preferences` 供用户自助管理。

### 2.4 1:1 陪伴时钟模式、连续情绪自然表达与轻量 Story Director
- **双模式时钟（`WORLD_CLOCK_MODE`）**：
  - `accelerated`（默认）：保持既有 `WORLD_TICK_SECONDS` / `WORLD_TICK_MINUTES` 加速推演；
  - `realtime`：`TimeEvolution.evolve()` 与 `WORLD_TIMEZONE` 现实时间 1:1 同步，消除个人陪伴用户的昼夜割裂。
- **连续情绪表达打通**：
  - `tick.py` 与 `messaging/service.py` 在 `continuous_emotion_enabled=True` 且存在 `(mood_valence, mood_arousal)` 时，经 `describe_emotion(v, a)` 渲染自然语言心境描述注入 Prompt，并在 `GET /api/v1/town/map` 暴露可选 `mood_valence` / `mood_arousal`。
- **轻量 Story Director（`src/core/world/story_director.py`）**：
  - 零 LLM 成本的确定性生活事件池（10 个贴合小镇日常的微事件，支持通过 World Pack `story_events.yaml` 自定义覆盖）；
  - `EventEvolution.evolve()` 在当前无活跃节日且满足冷却周期（默认每 2 虚拟日）时自动派发一条持续 1–2 虚拟日的动态生活事件，维持长期叙事活力。

### 2.5 人类“远方笔友”因果介入原语（`api/town.py` + `perception.py` + `TownInterventionPanel.tsx`）
- **小镇广场公告板**：
  - `GET /api/v1/town/bulletin` 与 `POST /api/v1/town/bulletin`（限流 `10/min`，经 `PromptGuard` + `admit_memory_text` 双重防护），写入 Redis `town:bulletin`（保留最近 10 条）并记录 `WorldEvent(event_type="bulletin")`；
  - `perception.py` 将近期广场公告合并进 `world_events` 注入角色决策，触发角色围绕人类话题的连锁反应。
- **远方邮寄礼物**：
  - `POST /api/v1/town/gift-drop`（限流 `10/min`）：从商店目录 `DEFAULT_CATALOG` 选择商品与寄语（经 `PromptGuard` 校验）寄送给指定活跃角色；
  - 原子更新角色 PG `inventory` 与情绪向量（正向提振 `valence +0.18, arousal +0.12`）、刷新 Redis 缓存并写入 `MemoryEpisode(action_id="receive_user_gift", importance=7)`。
- 前端 2D 地图页集成可折叠 `TownInterventionPanel`（寄礼物 / 贴公告）。

### 2.6 语音输入（STT）、陪伴导向首页与一键零配置 Demo
- **前端语音输入（`hooks/useVoiceInput.ts`）**：封装浏览器原生 Web Speech API（`zh-CN`），不支持时自动隐藏按钮，与已有 TTS 朗读组成语音双向对话。
- **首页视角优化（`routes/index.tsx`）**：突出“走进 2D 小镇 / 与角色对话”核心陪伴入口，运维指标退居次级状态栏。
- **零配置 Demo 编排（`docker-compose.demo.yml` + `scripts/seed_demo.py`）**：独立自包含 Compose 栈（不依赖主文件 `${VAR:?}` 必填插值），内置演示凭据、开启 `LLM_MOCK_ENABLED=true`、`EMBEDDING_PROBE_ENABLED=false` 与自动预导入示例角色，一行 `docker compose -f docker-compose.demo.yml up -d` 30 秒体验完整闭环。

---

## 3. 兼容性与验证约束

- **零破坏升级**：所有新表结构需求为 0（复用 `0027` 迁移与 Redis 键）；所有新配置项均向后兼容（`WORLD_CLOCK_MODE=accelerated`、`STORY_DIRECTOR_ENABLED=true`、`CRISIS_GUARD_ENABLED=true`、`SHARE_ADAPTIVE_MAX_IGNORED=3`）。
- **质量门禁**：新增后端模块全覆盖单元测试并纳入 `scripts/eval_behavior.py`，通过 `ruff check` 与 `mypy --strict`；所有前端新增组件严格拆分在 250 LOC 内。
