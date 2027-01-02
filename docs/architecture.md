# 总体架构设计

AI Town 是由大语言模型驱动的多智能体虚拟小镇与长期陪伴引擎。角色在持续运行的虚拟世界中自主生活、沉淀记忆、反思并规划行动，通过 Web 与 QQ（OneBot v11/v12）与用户建立长期互动。

> 历史演进记录见 [ADR 目录](adr/README.md) 与 [RFC 索引](rfc/README.md)；早期草稿已归档至 [docs/archive/](archive/README.md)。

## 1. 四平面架构

系统既支持单进程单容器运行（默认 `RUN_BACKGROUND_WORKERS=true`），也支持无状态 API 副本与分片 Worker 拆分部署（`RUN_BACKGROUND_WORKERS=false` + `python -m src.worker`）：

```text
                       Web (React 19)  /  QQ (OneBot v11/v12)
                                         │
                                    Nginx 反向代理
                                         │
          ┌──────────────────────────────┴──────────────────────────────┐
          ▼                                                             ▼
  API / Gateway 平面（无状态，可水平扩展）                   仿真与后台维护平面（支持分片）
  - FastAPI REST + SSE + /ws/chat + /ws/dashboard          - WorldEngine（分布式选主 + 演化链）
  - CORS（外层）+ AuthMiddleware（JWT / API Key）           - ActorSupervisor（blake2b 一致性分片）
  - DomainEventSubscriber（Pub/Sub + Stream 消费）         - System 1/2 认知 + ReAct + 记忆沉淀
  - OneBotAdapter（反向 WS + Redis Streams 队列）          - OutboxRelay / EmbeddingWorker / 维护循环
          │                                                             │
          └──────────────────────────────┬──────────────────────────────┘
                                         ▼
     PostgreSQL 18 + pgvector（单一事实真相源 + Outbox）   +   Redis 8（热缓存 / 锁 / 总线 / 原子控流）
```

### 目录与分层职责

后端严格保持单向依赖：`api/ → services/ → core/ → memory/modules/tools/ → db/llm/`，共享运行时依赖经 `src/runtime.py` 容器注入，禁止反向导入 `src/main.py`。

| 目录 | 职责 |
| --- | --- |
| `src/api/` | HTTP 路由、入参校验、RBAC 鉴权与响应序列化（按 `characters`、`town`、`messages`、`memory`、`admin`、`tools`、`notifications`、`interop`、`system` 拆分） |
| `src/services/` | 跨仓储编排层（`CharacterService`、`WorldService`、`MemoryService`、`ActionService`） |
| `src/core/` | 世界引擎（`world/`）、角色引擎（`character/`）、统一虚拟时钟（`clock.py`）、分布式锁与 fencing CAS（`locks.py`）、Outbox 中继（`outbox_relay.py`）、启动回灌（`rehydration.py`）、对账自愈（`reconcile.py`）、事件驱动唤醒（`wakeup.py`）与空闲 Eco 监控（`idle_monitor.py`） |
| `src/memory/` | 记忆写入与准入、Hybrid RRF 检索与分层缓存、双层反思、睡时认知整合、双时态 Person Memory（含防抖与原句溯源）、每日计划、日记、传闻传播、群活动与 O(1) 跨角色社交会话 |
| `src/actions/` | 声明式 World Pack 加载器（`configs/actions.yaml`，Pydantic `extra="forbid"` 零 `eval()`）与 `ActionRegistry` 候选硬过滤 |
| `src/tools/` | 18 个进程内 async 工具（`shop` / `knowledge` / `social` / `world` / `self_info` / `media`），由 `ToolRegistry` 统一校验参数、注入受控状态与超时保护 |
| `src/llm/` | 原生 `openai.AsyncOpenAI` 统一网关（零 LangChain 依赖）：持久连接池、多源失败冷却、双档位路由（`MODEL_CHAT` / `MODEL_UTILITY`）、Prompt 外置热加载与递归 Pydantic Schema 校验 |
| `src/messaging/` | 对话上下文装配与增量压缩、回复出站过滤、流式聊天 WS/SSE、跨进程领域事件订阅、主动分享（含收件人前置门控与防打扰退避）及承诺履约回信 |
| `src/cost_control/` | 按能力隔离（`chat` / `embed` / `media`）的 Redis Lua 原子熔断器与跨零点预留/结算预算管理器 |
| `src/security/` | 生产启动 fail-fast 校验、Prompt 注入防护、心理危机安全闸门与原子固定窗口限流 |
| `src/observability/` | OpenTelemetry（GenAI Semantic Conventions + 尾采样）、Prometheus 指标、structlog 脱敏 JSON 日志与 Langfuse 追踪 |

## 2. 真相源与一致性契约

详细决策见 [ADR-0004](adr/0004-postgresql-as-source-of-truth.md)：

| 数据域 | 权威存储 | 缓存 / 投影机制 |
| --- | --- | --- |
| 角色档案与实时状态 | PostgreSQL `characters`、`character_states`（`version` 乐观锁） | 提交后经 `fenced_state_write` 刷新 `char:{id}:state`；`reconcile.py` 单向 `pg_to_redis` 自愈 |
| 世界时间、事件与快照 | PostgreSQL `world_events`、`world_snapshots` | Leader 持 `world:fence:epoch` CAS 写 `world:state`；失锁立即中止 PG 续写 |
| 跨进程领域事件 | PostgreSQL `outbox_events` | 与业务同事务写入，`OutboxRelay`（`SKIP LOCKED`）投递至 Redis Streams + Pub/Sub |
| 情景记忆与向量索引 | PostgreSQL `memory_episodes`（16 HASH 分区 + `halfvec` HNSW） | 写入时 `materialized=false`，由 `EmbeddingWorker` 异步批量向量化与语义去重 |
| 用户私人记忆 | PostgreSQL `person_memories`、`person_memory_entries` | 按 `(character_id, user_id)` 隔离；支持遗忘、纠正、原句溯源与一键「重新认识」重置水位线 |
| 配置与工具开关 | `.env` + `configs/*.yaml` + Redis `config:overrides` / `tools:enabled` | 热更新后通过 `aitown:events:config.updated` 广播至全部副本 |

## 3. 核心运行链路

### 3.1 World Tick（世界演化）

- `WorldEngine` 通过 Redis 分布式锁（`world:tick:leader`）与单调递增 `world:fence:epoch` 选出唯一 Leader。
- 每 `WORLD_TICK_SECONDS` 按依赖顺序执行 5 个演化器：`TimeEvolution`（支持 `accelerated` 加速与 `realtime` 1:1 现实同步）→ `WeatherEvolution` → `SceneEvolution` → `ResourceEvolution` → `EventEvolution`（含零 LLM 成本 `StoryDirector` 限量微事件）。
- `world:state` CAS 校验通过后按周期写 `world_events` 差分事件与 `world_snapshots` 完整快照；若 fencing 拒写则立即放弃 Leader 并中止后续 PG 写库。

### 3.2 Character Tick（Virtual Actor + 双系统认知）

1. **事件驱动唤醒与分片**：`character_tick_loop` 先经 `char:wakeup:schedule`（Redis ZSet）筛选到期角色，再按 `blake2b` 分片投递给对应 `CharacterActor` 的串行 FIFO 邮箱。
2. **前置轻量预检与 System 1 快路径**：不触发 Embedding 与 LLM，先检查进行中动作耗时门控（`SKIP_BUSY`）与硬生理/作息稳态规则（极度疲惫、极度饥饿、低电量、睡眠时段直接输出确定性 `SYSTEM1` 决策）。
3. **System 2 深度感知与 ReAct**：拉取两级短 TTL 缓存的 Hybrid RRF 记忆、轻图关系事实、信念加权场景引力推荐（`scene_gravity.py`）与分层 Prompt（静态人设前缀激活 Prefix Caching）；若决策为 `use_tool` 则进入有界 ReAct 循环，校验内外层结果并捕捉 PIANO 预期偏差（`action_discrepancies`）。
4. **单事务执行与补偿**：在单个 PG 事务内提交 `ActionRecord`、`CharacterState`（CAS + 连续二维情绪演化）、`CharacterStateHistory`、`Plan` 变更、`OutboxEvent` 及 ReAct 暂存的送礼/关系/自然语言工具记忆摘要（`summarize_tool_memory`，避免原始字典截断污染记忆与陪伴视图）；若失锁或回滚则自动归还预扣的限量微事件与常规市场商品库存。
5. **记忆沉淀与群体动力学**：经显著性门禁与写前防投毒准入后写入 `memory_episodes`，随后触发反思检查、一手传闻扩散（禁止二跳洗白）及前置有效收件人门控的主动分享。

### 3.3 用户对话与隐私隔离

- 支持 WebSocket（`/ws/chat/{character_id}`，Token 级流式 + `cancel` 中断）、HTTP SSE（`POST /api/v1/messages/send/stream`）、REST 降级及 OneBot QQ（反向 WS + Redis Streams 断点续传）。
- 入站依次经心理危机安全闸门（`CrisisGuard`，命中直接路由专业援助热线且不入记忆）与注入拦截（`PromptGuard`）；出站经人设防泄漏过滤器清洗。
- **本轮无痕模式（`incognito=true`）**：全链路跳过长期 `PersonMemory` 抽取、承诺识别、会话摘要压缩，并在普通轮次上下文、档案预览与回忆纪念册导出中自动隔离。

## 4. 安全与容错基线

- **中间件顺序**：`CORSMiddleware` 位于 `AuthMiddleware` 最外层，确保跨源 `OPTIONS` 预检与 `401`/`429` 响应均正确携带 CORS 头。
- **生产 fail-fast**：`ENVIRONMENT=production` 时强制拦截默认弱口令、空/通配符 `CORS_ORIGINS` 与缺失 `ONEBOT_ACCESS_TOKEN`；启动期同步校验 `EMBEDDING_DIM` 物理列与模型实时输出维度。
- **短事务原则**：所有 LLM/Embedding HTTP 请求一律在数据库会话外执行，避免连接池饥饿与长事务锁表；嵌套批处理统一通过 `savepoint()` 保证回滚时同步撤回 `post_commit` 回调。
