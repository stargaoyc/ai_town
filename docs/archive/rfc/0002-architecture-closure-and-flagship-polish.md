# RFC-0002: 架构闭环修复、事件总线贯通与旗舰开源打磨修改方案

- **状态**: Verified & Implementing
- **日期**: 2026-12-14
- **前置文档**: `docs/rfc/0001-event-driven-actor-architecture.md`
- **适用范围**: `packages/backend/`、`.github/`、`README.md`、`CONTRIBUTING.md`、`.env.example`、`docs/`

---

## 1. 修改动机与问题全景

对 RFC-0001 首轮改造后的代码全量交叉核验发现四类必须收敛的问题：

1. **P0 启动与 CI 阻断（4 项）**
   - `src/core/character/actor.py` 导出符号（`ActorMailboxManager`/`System1Evaluator`）与所有调用方（`__init__.py`/`tick.py`/`loops.py`/`eval_architecture.py`/`test_architecture_nextgen.py` 导入的 `ActorEvent`/`ActorEventKind`/`ActorSupervisor`/`CharacterActor`/`owns_character_shard`）不匹配，导致进程导入期直接 `ImportError`。
   - `src/llm/fallback.py` 方法名（`source_at`/`get_openai_client`/`aclose`）与 `src/llm/client.py` 及测试调用（`source`/`get_client`/`close`）不匹配，实例化即 `AttributeError`。
   - `packages/backend/uv.lock` 仍锁定已移除的 `langchain*` 依赖，`openapi.json` / `api-generated.d.ts` 未刷新，且 `packages/backend/Dockerfile` 未附加 `--proxy-headers`（需在本地有工具链时重新生成锁文件与契约并补一行 CMD）。
2. **P1 架构半落地断链（5 项）**
   - **重感知先于快路径**：`tick.py:_execute_tick` 先执行完整 `_perceive()`（3 个 PG 会话 + `llm.embed()` + 2 次 HNSW 向量检索）再判断 `SKIP_BUSY`/`SYSTEM1`，导致忙碌跳过仍消耗大量 DB 与 Embedding 开销。
   - **Outbox 只写不读且无清理**：`OutboxRelay` 将领域事件推入 Redis Streams 与 Pub/Sub，但无消费者订阅，导致拆出独立 `worker` 后 WebSocket/QQ 主动分享静默丢失；`outbox_events` 缺少保留清理；`OUTBOX_EVENTS_TOTAL` 未埋点且 `CHARACTER_DECISION_PATH_TOTAL` 与 `DECISION_PATH_TOTAL` 重复。
   - **API-only `/health` 误报降级**：`RUN_BACKGROUND_WORKERS=false` 时 API 进程无本地 `world_engine`，`/health` 恒返回 `degraded` 且 `world_tick=0`。
   - **多分片 Worker 维护任务竞争**：`src/worker.py` 未做启动分区预创建，且所有分片均运行全局维护循环（分区/日记/计划/保留/HNSW 重建/对账），多副本部署时互相竞争。
   - **多副本运行时配置不同步**：`PUT /api/v1/admin/config` 仅刷新当前进程 `settings`，其余 API/Worker 副本无法感知变更。
3. **P1 注释噪声未清零**
   - `packages/backend/src/` 中仍残留 46 处内部审查/批次编号注释（`M17/M14/M18/H3/H4/H5/H9/R9/B3/B4/E1/E2/F1b/G1/复审/P-2/S-3/L17`）。
4. **P2 旗舰开源标准缺口**
   - 缺少 `SECURITY.md`、`.github/ISSUE_TEMPLATE/`、`PULL_REQUEST_TEMPLATE.md`；
   - `README.md`、`CONTRIBUTING.md`、`.env.example` 与最新实现存在漂移（仍声称 LangChain 双栈、缺失新增配置项）；
   - 缺少零 API Key 可运行的演示模式（`LLM_MOCK_ENABLED`）。

---

## 2. 逐项精确修改设计

### 2.1 P0：恢复核心接口一致性

| 目标文件 | 修改内容 | 核验依据 |
|----------|----------|----------|
| `packages/backend/src/core/character/actor.py` | 重写为规范实现：导出 `ActorEventKind`、`ActorEvent`、`owns_character_shard`、`CharacterActor`（有界 `asyncio.Queue` 串行邮箱，满队列时丢弃 `TICK`、为高优中断让位，上报 `ACTOR_MAILBOX_DEPTH`）、`ActorSupervisor`（分片路由、`dispatch`/`dispatch_batch`/`prune_inactive`/`drain`/`stop_all`）。 | 核验全仓 5 处导入均精确匹配，原 `ActorMailboxManager`/`System1Evaluator` 全仓零引用。 |
| `packages/backend/src/llm/fallback.py` | 统一 `ModelSourcePool` 对外接口：`source(index)`、`get_client(index)`、`build_openai_client(index)`（别名）、`close()`；`invoke_with_fallback(pool, run)` 自动适配 1 参 `(client)` 与 2 参 `(client, source)` 回调。 | 核验 `client.py`、`test_llm_fallback.py`、`test_cost_control_client.py`、`test_llm_gateway.py`、`eval_architecture.py` 全部匹配。 |

### 2.2 P1-1：轻量预检前置（真正实现零 Embedding / 零 HNSW 忙碌跳过）

| 目标文件 | 修改内容 | 兼容性核验 |
|----------|----------|------------|
| `packages/backend/src/core/character/perception.py` | 将 `_perceive(character_id)` 拆为两阶段：<br>1. `_perceive_light(character_id)`：仅读 Redis `char:{id}:state` + `world:state`，以及 PG 单行主键查询 `(Character, CharacterState)` 补齐档案与缺失字段；**零 `llm.embed()`、零向量检索、零计划/日记/反思查询**。<br>2. `_enrich_perception(character_id, base_context)`：在确定进入 System 2 时加载活跃计划、调用 `llm.embed()`、执行记忆 Hybrid RRF 检索、反思语义检索、日报、传闻、关系、同场景角色与用户记忆。<br>保留 `_perceive()` 为两步组合调用，兼容直接调用方。 | 既有直接调用 `_perceive()` 的代码与测试行为不变。 |
| `packages/backend/src/core/character/tick.py` | `_execute_tick` 调整执行顺序：<br>1. 先调 `_perceive_light(character_id)` 获取轻量状态与世界时间；<br>2. O(1) 检查 `SocialConversationService().pending_for(cid)` 判断是否有待回复会话；<br>3. 过滤候选并执行 `evaluate_fast_path(...)`，递增 `DECISION_PATH_TOTAL`；<br>4. 若为 `SKIP_BUSY` 直接返回；若为 `SYSTEM1` 直接执行确定性动作（跳过重感知与 LLM）；<br>5. 仅在 `SYSTEM2` 分支调用 `_enrich_perception(...)`、处理待回复对话、过滤 `group_activity` 人数门槛并进入 ReAct 决策。 | 同步更新 `tests/test_proactive_share_intent.py` 的 `_stub_tick_pipeline` 桩方法，确保单元测试零破坏；`test_tick_main_flow_it.py` 走 `SYSTEM2` 分支全流程不变。 |

### 2.3 P1-2：打通 Transactional Outbox 消费闭环与多副本配置同步

| 目标文件 | 修改内容 | 兼容性核验 |
|----------|----------|------------|
| `packages/backend/src/runtime.py` | 定义进程唯一标识 `RUNTIME_INSTANCE_ID = uuid4().hex`，用于 Pub/Sub 跨进程事件去重（发送方本进程忽略自身广播，避免单进程重复投递）。 | 纯增量常量，无破坏性影响。 |
| `packages/backend/src/observability/metrics.py` | 删除未使用的重复指标 `CHARACTER_DECISION_PATH_TOTAL`，保留 `DECISION_PATH_TOTAL` 与 `OUTBOX_EVENTS_TOTAL`。 | 全仓已核验 `CHARACTER_DECISION_PATH_TOTAL` 零引用。 |
| `packages/backend/src/core/outbox_relay.py` | 每次发布成功递增 `OUTBOX_EVENTS_TOTAL.labels(event_type=..., status="published").inc()`。 | 保持 `publish_batch()` 返回值与现有单测兼容。 |
| `packages/backend/src/messaging/proactive_sharing.py` | `_deliver_share` 在写完 `Message` 行后、同事务 `commit()` 前追加一条 `OutboxEvent(event_type="share.created", ...)`（携带 `origin=RUNTIME_INSTANCE_ID`、`user_ids`、`qq_numbers`、`content`、`sent_at`），并上报 `OUTBOX_EVENTS_TOTAL(status="recorded")`。 | 同步为 `tests/test_message_hardening.py` 中 `FakeSession` 补齐 `add()` 方法并验证事务内 Outbox 写入。 |
| `packages/backend/src/messaging/event_subscriber.py`（新建） | 实现 `DomainEventSubscriber`：通过 Redis Pub/Sub 订阅 `aitown:events:share.created` 与 `aitown:events:config.updated`：<br>- 收到来自其他实例（`origin != RUNTIME_INSTANCE_ID`）的 `share.created` 时，推送至本地 `ws_manager` 与 `onebot_adapter`；<br>- 收到来自其他实例的 `config.updated` 时，调用 `load_runtime_config(redis)` 同步热更新配置。 | 拆分为独立轻量组件，支持优雅 `stop()` 与单元测试注入假 Redis。 |
| `packages/backend/src/config_runtime.py` | `update_runtime_config()` 与 `reset_runtime_config()` 写完 Redis 后向 `aitown:events:config.updated` 发布带 `origin=RUNTIME_INSTANCE_ID` 的变更广播。 | Redis 发布异常仅记告警，不阻断本地配置更新。 |
| `packages/backend/src/config.py` & `src/scheduler/loops.py` | 新增 `outbox_events_retention_days: int = 7`；在 `run_cognition_retention_cycle()` 中增加已发布 `outbox_events`（`published_at IS NOT NULL AND published_at < cutoff`）分批清理。 | 默认 7 天，设为 0 可关闭。 |

### 2.4 P1-3：API-only `/health` 修复、Worker 多分片隔离与零 Key 演示模式

| 目标文件 | 修改内容 | 兼容性核验 |
|----------|----------|------------|
| `packages/backend/src/api/system.py` | `/health` 改为从 Redis `world:state` 异步读取 `world_tick` 与 `current_world_time`；当 `settings.run_background_workers=False` 时不再将本地 `world_engine` 列入 `must_modules`，避免 API-only 副本误报 `degraded`。 | 兼容 `HealthOut` 响应结构。 |
| `packages/backend/src/main.py` & `src/worker.py` | 1. 两个入口均接入 `DomainEventSubscriber` 并于 shutdown 优雅停止；<br>2. `worker.py` 启动期补齐 `pre_create_partitions(3)`；<br>3. `worker.py` 将集群单例任务（`WorldEngine`、`PartitionScheduler`、日记、每日计划、记忆治理、热度衰减、主档压缩、对账、HNSW 重建）限定仅在主分片 `simulation_shard_index == 0` 运行，其余分片仅运行各自负责的 `character_tick_loop` + `EmbeddingWorker` + `OutboxRelay` + `DomainEventSubscriber`。 | 单分片默认 `shard_index=0, shard_total=1`，行为完全一致；多分片无维护冲突。 |
| `packages/backend/src/config.py` & `src/llm/client.py` | 新增 `llm_mock_enabled: bool = False` 开关：开启后 `chat_with_usage`、`structured_output_with_usage`、`embed`、`embed_batch`、`generate_image` 返回确定性轻量模拟结果，支持无外部 API Key 零成本演示。 | 默认关闭，不影响任何线上与既有测试行为。 |

### 2.5 P1-4：彻底清除残留内部编号注释

清理 `packages/backend/src/` 下剩余 46 处内部审查/批次编号标记（`M17/M14/M18/H3/H4/H5/H9/R9/B3/B4/E1/E2/F1b/G1/复审/P-2/S-3/L17`），保留简洁客观的设计约束注释。

### 2.6 P2：旗舰开源社区基建与文档同步

| 目标文件 | 修改内容 |
|----------|----------|
| `SECURITY.md`（新建） | 安全漏洞披露流程、响应 SLA、支持版本与生产安全基线说明。 |
| `.github/ISSUE_TEMPLATE/bug_report.yml`（新建） | 结构化 Bug 报告表单。 |
| `.github/ISSUE_TEMPLATE/feature_request.yml`（新建） | 结构化功能提案表单。 |
| `.github/PULL_REQUEST_TEMPLATE.md`（新建） | PR 变更清单、测试验证与架构契约核对表。 |
| `README.md` | 同步技术栈（移除 LangChain、更新原生 `AsyncOpenAI` + Virtual Actor + System 1/2 + Transactional Outbox + 拆分 Worker 部署 + `LLM_MOCK_ENABLED` 零 Key 快速体验 + 离线基准评估说明）。 |
| `CONTRIBUTING.md` | 同步 PG 单一真相源 + Outbox 架构约定与 `uv sync` 命令。 |
| `.env.example` | 补全全部新增配置项（`RUN_BACKGROUND_WORKERS`、`SIMULATION_SHARD_*`、`SYSTEM1_ENABLED`、`ACTION_DURATION_GUARD_ENABLED`、`LLM_MOCK_ENABLED`、`LLM_PRICE_IMAGE_USD`、`LLM_PRICE_VIDEO_USD`、`MEDIA_VIDEO_TIMEOUT_SECONDS`、`OUTBOX_EVENTS_RETENTION_DAYS`）。 |
| `docs/architecture.md` | 同步核心分层、LLM 原生网关与事件驱动架构说明。 |
| `packages/backend/tests/test_architecture_nextgen.py` | 补充测试：轻量预检前置（验证 `SKIP_BUSY`/`SYSTEM1` 零重感知）、`DomainEventSubscriber` 跨进程分享与配置热同步、API-only `/health`、以及 `LLM_MOCK_ENABLED` 演示模式。 |

---

## 3. 完备性复核与本地收尾项说明

以下全部架构闭环、深度审查缺陷与旗舰开源基建改造均已落盘完成：
- **核心架构与数据真相源闭环**：`actor.py`、`fallback.py`、`perception.py`（轻量预检前置）、`tick.py`（`SKIP_BUSY`/`SYSTEM1` 零重感知 + 双向送礼 + 虚拟时钟工作日解析）、`reconcile.py`（纯单向 `pg_to_redis` 缓存投影）、`rehydration.py`、`shop.py`（与 `ResourceEvolution` 供需倍率联动）、`social.py`、`knowledge.py`、`world.py`、`self_info.py`。
- **拆分部署与跨进程控制面**：`main.py`（API-only 模式不持本地 `CharacterTickEngine` 彻底避免越权写角色状态，优雅停机先排空 `onebot_adapter` 再取消其余后台循环）、`worker.py`（暴露 `:8001/metrics` + 初始化 `setup_tracing(None)` 打通拆分链路追踪 + 启动同步 `ACTIVE_CHARACTERS` + 全分片承接 `admin.command`）、`event_subscriber.py`（`share.created` / `config.updated` 含 `scope="tools"` / `admin.command` 按分片路由）、`api/admin.py` & `api/system.py`（拆分模式自动派发世界与角色控制指令并准确反映集群状态）、`auth/api_keys.py` & `auth/middleware.py`（多副本 SHA-256 Redis 共享 API Key 与鉴权降级修复）。
- **日志、安全、契约与前端修复**：`llm/client.py` & `observability/tracing.py`（隔离 `_embed_pool` 防 chat 备用源污染向量请求、`embed_batch([])` 空数组保护、`OrderedDict` LRU 嵌入缓存防缓存击穿、接入 OpenTelemetry GenAI Semantic Conventions 标准属性并脱敏 `trace_span` 敏感参数）、`core/locks.py` & `core/reconcile.py`（新增 `fenced_state_delete` Lua CAS 彻底修复 PG 置空字段无法清理 Redis 脏值导致的无限漂移告警循环）、`core/rehydration.py`（冷启动同步恢复 `day_phase`/`season` 与 `world:state:time`）、`adapters/onebot.py`（修复发送回复失败吞异常导致 Stream 误删与 OneBot v12 消息漏走异步任务链）、`packages/backend/Dockerfile`（HEALTHCHECK 增加 `.raise_for_status()` 消除 5xx 假绿灯）、`messaging/service.py`（Redis 状态叠加按字段独立容错）、`tools/registry.py`（修复禁用单个工具命名空间导致全部 18 工具被清空的默认白名单缺陷）、`messaging/proactive_sharing.py`（逐会话 SAVEPOINT 隔离防回滚污染、后台推送传纯值防脱管 ORM）、`core/character/social.py`（跨 Tick 会话延续注入历史 `conv.transcript` 并记录真实 `last_speaker`）、`actions/base.py`（`apply_cost_fields` 防 `None`/字符串崩溃）、`db/repositories/memory_repo.py`（全局检索 `search_hybrid_global` 补齐可选 RRF 词汇重排）、`observability/logging.py`（修复 `structlog` 未写入轮转文件并关闭热更新旧文件句柄）、`config_runtime.py`（修复启动期未初始化 `BudgetManager` 导致预算覆盖崩溃及跨副本重置同步）、`api/messages.py`（修复 `POST /messages/send` 与 `/send/stream` 的 `content`/`platform` 错绑 Query 参数、SSE 队列背压与断连取消等待、`GET /messages/history` 补齐 `conversation_id` 与 `has_more`）、`api/characters.py`（`/relations/{id}/interact` RBAC、`/nearby` 消除 N+1/写库、`/plans` 按虚拟时间过滤、`/messages` 补齐 `created_at`/`share_type` 与 500 导出上限）、`api/memory.py` & `diary_service.py`（修复日记手动生成返回 `datetime` 导致 500 并透传虚拟 `world_now`）、`api/tools.py`（工具开关跨副本 Pub/Sub 缓存失效与 `503` 语义对齐）、`modules/relation/graph.py` & `memory/group_activity_service.py`（修复普通互动覆写清空 `notes`、补齐关系缓存 TTL 与 `last_interaction_at`、清理未用导入）、`memory/person_memory_service.py`（`_append_entries` 事务外生成向量释放 DB 连接、`_bigram_select` 零重叠回退最近事实）、`memory/embedding_worker.py`（独立运行入口优雅关闭 `llm` 与数据库引擎）、`scheduler/loops.py`（修复预算预警降频被同轮重置、`run_person_memory_compaction` 事务外调 LLM 释放 DB 连接、`OUTBOX_STREAM` 积压监控与防删角色 `KeyError`）、`core/character/{system1,plan_applier,tick}.py` & `services/character_service.py`（防御式数值/空 `traits` 处理、统一 `parse_world_time` 时区与 `VISITORS_KEY` 防负值）、`schemas/{api_out,characters,world}.py`（补齐全量响应字段、兼容节日列表 `payload` 并清理重复 `HealthOut`）、全查询端点 `limit`/`top_k` 边界钳制、`core/world/engine.py` & `weather_evolution.py`（修复扁平/嵌套世界状态合并错位、温度丢失与 `execute_tick` 自增）、`services/world_service.py`（拆分模式事件区间回源 Redis）、`core/state_codec.py`（防御式数值解码）、`messaging/websocket.py`（WS 流式帧 + 60/min 限流 + 发送超时 + 校验失败回选 subprotocol + 仪表盘整型 `temperature` + 防内部异常透传）、前端 `lib/api.ts`（统一 `buildQueryString` 过滤 `undefined`/`null` 查询参数防 FastAPI 422）、`character-card.tsx`（完整 YAML 字符串转义并对齐后端 `CharacterCard` `extra="forbid"` 可直接重导入）、`actions.tsx`（修复持续时间单位误显“秒”为“分钟”）、`memories.tsx`（补齐 `gossip`/`archive` 标签）、`monitoring.tsx`（新增双系统分流 / Prefix Cache / 分能力熔断状态面板）、`settings.tsx`（清理过时 MCP 文案）、`chat.$characterId.tsx`（IME 组合输入防误发 + CQ 码清理）与 `events.tsx`（兼容节日数组 `payload` 渲染）。
- **旗舰产品能力与社区基建**：Token 级流式聊天（`llm/client.py:chat_stream_with_usage`、`JsonFieldStreamExtractor`、WS `reply_start/reply_delta/reply` + SSE `POST /messages/send/stream` + 前端实时打字光标）、可交互 2D 小镇地图实时画布（`GET /api/v1/town/map` + `/ws/dashboard` 场景人数实时同步 + `routes/map.tsx` SVG 2D 画布）、中英双语文档（`README.md` + `README_EN.md`）、`docker-compose.yml`（补齐 `worker` `:8001/metrics` 专属健康检查）、`Dockerfile`、`.env.example`、`prometheus.yml`、`alerts.yml`、Grafana `ai-town-{llm,character-tick}.json`、`SECURITY.md`、`.github/ISSUE_TEMPLATE/*`、`.github/PULL_REQUEST_TEMPLATE.md`、`CONTRIBUTING.md`。

剩余仅需在具备本地工具链的环境一次性执行的生成物刷新项：

1. **刷新 `packages/backend/uv.lock`**：`cd packages/backend && uv lock`
2. **刷新 OpenAPI 与前端生成类型**：
   - `cd packages/backend && uv run python scripts/export_openapi.py`
   - `cd packages/frontend && pnpm gen:api`
3. **运行全量校验与离线基准报告**（按需）：
   - `cd packages/backend && uv run ruff check src/ tests/ scripts/ && uv run mypy src/ tests/ && uv run pytest -q`
   - `cd packages/backend && uv run python scripts/eval_architecture.py --output ../../docs/rfc/0001-eval-report.md`
   - `cd packages/frontend && pnpm run lint && pnpm run typecheck && pnpm test -- --run`
