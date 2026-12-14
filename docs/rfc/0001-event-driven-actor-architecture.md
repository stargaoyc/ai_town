# RFC-0001: AI Town 事件驱动 Virtual Actor 与统一网关架构演进

- **状态**: Accepted / Implementing
- **日期**: 2026-12-14
- **关联文档**: 取代 `docs/adr/0001-redis-as-source-of-truth.md`（过渡期保留只读兼容），修订 `docs/adr/0003-multi-model-fallback-cooldown.md`
- **影响范围**: 后端仿真核心、LLM 网关、成本与熔断、数据层与检索、服务拓扑、前端实时链路

---

## 1. 背景与问题陈述

AI Town 当前版本为单进程 FastAPI 轮询单体，在 20~50 个常驻角色、多渠道（Web + QQ/OneBot）并发交互的运行条件下，暴露出以下结构性瓶颈：

### 1.1 架构级瓶颈
1. **固定周期全量轮询与仿真时间失真**：每 30 秒唤醒全部活跃角色执行全量感知与 LLM 决策，未校验 `current_action.end_time`，且将虚拟分钟直接叠加至现实 UTC 时间。一次 480 虚拟分钟的睡眠在 30 真实秒后即被新决策覆盖，导致动作耗时失效、算力空转。
2. **四面混部导致无法水平扩展**：在线 API/WS、OneBot 网关、世界/角色仿真、以及 9 个后台维护循环（分区管理、HNSW 重建、记忆压缩、日记、对账等）全部运行在单个 FastAPI 进程内。扩展 API 副本会导致维护任务重复执行，同时进程内 `WebSocketManager`、`APIKeyManager`、`RuntimeConfig` 无法跨实例共享。
3. **过重的双写状态机**：在峰值 < 10 TPS 的负载下，将 Redis 作为实时状态真相源、PG 作为镜像，迫使系统维护双写顺序、Fencing 锁、优先修复队列、10 分钟周期版本仲裁对账、启动回灌以及三份场景占用计数，复杂度远超收益且仍存在旁路撕裂。
4. **LLM 栈冗余与资源泄漏**：仅为调用 `ainvoke` 与 `with_structured_output` 引入完整 LangChain 依赖栈；每次调用新建未释放的 `ChatOpenAI`/`AsyncOpenAI` 客户端；嵌套 JSON Schema 转换时丢失子结构；全局单一熔断器导致 Embedding 抖动拖垮用户聊天；图/视频生成绕过预算与熔断。

### 1.2 关键功能与安全缺陷
- 决策 Prompt 将饱腹度 `satiety` 渲染为 `饥饿`，导致生理语义反转。
- `plans` 注入决策 Prompt 时未携带 `plan.id`，`planChanges` 无法生效。
- `SocialConversation` 状态机断路（`pending` 未转 `active`）、待回复台词未持久化，且依赖全库 `REDIS SCAN`。
- `MessageService` 上下文压缩在会话超过 50 条后每条消息重复触发全量 LLM 摘要；WebSocket 聊天未注入 `redis` 导致丢失世界上下文。
- `embedding_dim_sync` 遗漏 `person_memory_entries` 表，且清空向量后未重置 `materialized = FALSE`。
- 容器 `uvicorn` 未开启 `--proxy-headers`，Nginx 反代下全站共享单一 IP 限流桶。
- 前端地图页依赖的 `/api/v1/town/scenes` 未返回实时拥挤度与在场人数；聊天 WS 未处理 `share`/`error` 帧。

---

## 2. 架构设计目标

| 维度 | 目标 |
|------|------|
| **仿真真实度** | 严格遵守虚拟时钟与动作耗时；支持突发事件与社交互动中断唤醒 |
| **推理成本** | 引入 System 1 / System 2 双系统分层 + Prefix Cache 友好 Prompt，常规运行 LLM 调用量下降 >= 60% |
| **一致性** | PostgreSQL 作为业务与状态单一真相源，Redis 回归缓存、限流、配额与事件总线角色 |
| **可扩展性** | 拆分无状态 API 进程与有状态 Simulation/Maintenance Worker，支持一致性哈希分片 |
| **韧性与隔离** | 移除 LangChain，统一持久化 `AsyncOpenAI` 连接池；按能力（chat/embed/media）隔离原子熔断器；消除预算跨日漂移 |
| **代码洁净度** | 移除历史审查编号与补丁叙事注释，仅保留解释系统不变量与约束的简洁注释 |

---

## 3. 目标架构设计

### 3.1 四平面拓扑

```text
+-------------------------------------------------------------------------+
| 1. Access & Gateway Plane (Stateless, Horizontally Scalable)            |
|    API / WebSocket / OneBot Gateway  (src/main.py, RUN_WORKERS=false)   |
|    - 仅承载 HTTP/WS/OneBot 收发、鉴权、限流与查询编排                     |
|    - uvicorn --proxy-headers 对齐反向代理真实客户端 IP                    |
+------------------------------------+------------------------------------+
                                     | Events / Commands
+------------------------------------v------------------------------------+
| 2. Event Backbone (Redis Streams / PubSub)                              |
|    - onebot:events (入站可靠投递 + 死信隔离)                              |
|    - social:conv:* (O(1) 活跃会话索引 + 有序台词流)                       |
+------------------------------------+------------------------------------+
                                     |
+------------------------------------v------------------------------------+
| 3. Simulation & Cognition Plane (Worker Process: src/worker.py)         |
|    - WorldEngine (单 Leader 推进虚拟时钟/天气/场景/资源/节日)             |
|    - ActorSupervisor (一致性哈希分片 + 每角色单线程异步邮箱)               |
|      * System 1: 忙碌门控 + 生理稳态确定性策略 (< 1ms, $0)                |
|      * System 2: LLM 规划/ReAct/社交/反思 (仅在空闲或中断时唤醒)          |
|    - Async Maintenance: EmbeddingWorker / Partition / Retention / Diary |
+------------------------------------+------------------------------------+
                                     |
+------------------------------------v------------------------------------+
| 4. Unified Infrastructure Plane                                         |
|    - PostgreSQL 18 + pgvector (单一事实真相源 + Hybrid RRF 检索)          |
|    - Redis 8 (热状态缓存 / 原子配额 / 按能力隔离熔断器 / 限流)            |
|    - Native AsyncOpenAI Gateway (持久化连接池 / 递归 Strict Schema)       |
+-------------------------------------------------------------------------+
```

### 3.2 统一虚拟时钟 (`src/core/clock.py`)

全系统统一由 `core.clock` 解析与换算世界时间，消除跨模块重复实现：
- `parse_world_time(raw)`：统一兼容 ISO 8601、JSON 二次编码串、naive 时间（补东八区 `+08:00`）。
- `compute_action_end_time(world_now, duration_minutes)`：动作截止时刻严格定义在**虚拟时间轴**上（`world_now + timedelta(minutes=duration_minutes)`），不再混用 `datetime.now(UTC)`。
- `is_action_active(current_action, world_now)`：基于虚拟时钟判定当前动作是否仍在进行中。

### 3.3 Virtual Actor 与双系统决策 (`actor.py` + `system1.py`)

#### Actor 邮箱模型
- 每个活跃角色在 `ActorSupervisor` 中对应一个 `CharacterActor`，持有有界 `asyncio.Queue` 邮箱与单协程消费循环，保证同一角色所有事件（定时调度、社交待回复、世界事件中断、管理强刷）严格串行执行，避免进程内同角色竞态。
- 支持多副本分片：`SIMULATION_SHARD_INDEX` / `SIMULATION_SHARD_TOTAL` 按 `blake2b(character_id) % total == index` 静态划分归属，消除跨实例盲抢锁。

#### 双系统分层决策（Dual-Process）
每次角色事件触发时按以下优先级判定：
1. **忙碌跳过（`skip_busy`）**：若 `is_action_active(state.current_action, world_now)` 为真，且无高优先级中断（待回复社交会话、生理危机、显式 `force_tick`），直接返回，消耗 0 次 LLM。
2. **System 1 确定性快路径（`system1`）**：满足硬生理稳态条件时直接产出 `DecisionResult` 并进入统一事务执行与记忆沉淀，不调用 LLM：
   - 极端疲劳（`stamina <= 15`）：在居住类场景直接 `sleep`，其余场景直接 `relax`。
   - 极端饥饿（`satiety <= 15`）：资金充足时在居住场景执行 `eat_at_home`，其余场景执行 `eat`。
   - 手机低电（`phone_battery <= 10`）：在居住场景直接 `charge_phone`。
   - 睡眠窗口内且无待办中断且已在居住场景且 `stamina < 85`：直接 `sleep`。
3. **System 2 LLM 慢路径（`system2`）**：仅当动作结束进入空闲态、存在社交互动或突发世界变化时，拉起完整语义检索与 ReAct 决策。

### 3.4 统一原生 LLM 网关（去 LangChain）

1. **移除 LangChain**：删除 `langchain`、`langchain-openai`、`langchain-core` 依赖，全部统一到 `openai.AsyncOpenAI`。
2. **持久化连接池**：`ModelSourcePool` 懒创建并缓存每个源的 `AsyncOpenAI` 实例；应用关闭时调用 `await pool.close()` 释放全部 HTTP 连接池。
3. **源信息透传**：`invoke_with_fallback` 将 `(client, source)` 一并传入回调，确保切换到备用源时同步切换 `source.model` 与协议适配（如 OpenRouter 检测基于 `source.base_url` 而非主源配置）。
4. **递归 Schema 构建**：`_schema_to_pydantic` 递归解析 `object.properties`、`array.items`、`enum`（映射 `Literal`）与 `required`，完整约束嵌套结构（`planChanges`、`createPlanChanges`、`reflections`、`plans`）。
5. **KV-Cache 友好 Prompt 分层**：
   - `decision.yaml` 与 `chat.yaml` 将跨轮次静态规则、安全约束与角色人设收拢至 `system_template`（固定前缀）；
   - 将实时状态、检索记忆、世界动态、对话历史放入 `template`（动态后缀），并采集供应商返回的 `cached_tokens` 指标。
6. **媒体生成纳管**：`generate_image` 与 `generate_video` 接入 `capability="media"` 的熔断器与单次定额预算（`llm_price_image_usd`、`llm_price_video_usd`）；视频后台轮询超时独立配置为 `media_video_timeout_seconds`（默认 900s）。

### 3.5 原子韧性与成本控制

- **按能力隔离熔断器**：`CircuitBreaker` 支持 `capability` 维度（`chat` / `embed` / `media`），对应独立键 `llm:circuit_breaker:{capability}`；全部状态转换（`can_execute` / `record_success` / `record_failure`）收口到 Redis Lua 原子脚本，消除并发丢计数与状态覆盖。
- **跨零点安全预算**：`reserve()` 绑定预留时的 UTC 日期键并返回 `(date_key, amount)`，结算与释放严格回写同一日期键；Lua 结算与释放均钳制 `reserved >= 0`，杜绝跨 UTC 00:00 负值或永久占位。

### 3.6 社交会话、记忆检索与数据层加固

1. **O(1) 社交会话状态机**：移除 `redis.scan`，使用 `social:conv:active`（Set）与 `social:conv:pair:{min_id}:{max_id}`（String -> `conv_id`）索引会话；`advance_turn` 自动将 `pending` 推进为 `active`；会话内持久化有序 `transcript`（JSON 列表），`_handle_pending_conversations` 真正写入对方台词、递增轮数并在终止时落库双方记忆。
2. **Hybrid RRF 检索**：`MemoryRepository.search_hybrid` 结合 pgvector 语义排名、关键词相关性与时间/重要度评分，提升专有名词与近期事件召回。
3. **完整向量维度同步**：`sync_embedding_dim` 与 `check_embedding_dim` 覆盖全部三张向量表（`memory_episodes`、`reflections`、`person_memory_entries`）；维度变更清空 `memory_episodes.embedding` 时同步重置 `materialized = FALSE, fail_count = 0, next_retry_at = NULL`，确保 `EmbeddingWorker` 自动回填。
4. **会话摘要增量压缩**：`_maybe_compress_context` 仅统计 `created_at > compressed_at` 的新增消息数，达到阈值才触发摘要，避免 50 条后每条消息重复压缩。

---

## 4. 量化指标与评估体系

为客观衡量架构升级效果，建立可复现的离线基准与线上 Prometheus 指标体系：

### 4.1 线上可观测指标（新增）
| 指标名 | 类型 | 标签 | 含义 |
|--------|------|------|------|
| `ai_town_decision_path_total` | Counter | `path` (`skip_busy`/`system1`/`system2`) | 决策分流占比，直接反映成本优化幅度 |
| `ai_town_actor_mailbox_depth` | Gauge | `character_id` | Actor 邮箱积压深度，监控仿真背压 |
| `ai_town_llm_prompt_cache_tokens_total` | Counter | `model`, `kind` (`cached`/`uncached`) | Prefix Cache 实际命中率 |
| `ai_town_circuit_breaker_state` | Gauge | `capability` (`chat`/`embed`/`media`) | 各能力熔断状态（0=CLOSED, 1=HALF_OPEN, 2=OPEN） |

### 4.2 离线评估基准 (`packages/backend/scripts/eval_architecture.py`)
在标准 24 角色 × 1 虚拟日（144 世界 Tick，默认 20x 时钟倍率）仿真基准上对比 v1（固定轮询单体）与 v2（事件驱动 Actor + System 1/2 + 原生网关）：

| 评估指标 | v1 基线 | v2 目标 | 验收门槛 |
|----------|---------|---------|----------|
| 每虚拟日决策 LLM 调用次数（24 角色） | 3,456 次 | <= 1,100 次 | 下降 >= 65% |
| 动作耗时遵守率（进行中动作不被打断） | 0.0% | >= 99.0% | >= 98% |
| System 1 + 忙碌跳过分流率 | 0.0% | >= 65.0% | >= 60% |
| 每 1,000 次 LLM 调用新建 HTTP 客户端数 | 1,000 | 1 | <= 2 |
| 社交会话查找 Redis 复杂度 | O(N) SCAN | O(1) GET/SMEMBERS | 0 次 SCAN |
| Embedding 故障对 Chat 可用性影响 | 100% 级联熔断 | 0% 影响 | 完全隔离 |
| 预算跨 UTC 零点 `reserved` 漂移量 | > 0（泄漏/负值） | 0.0 | 严格等于 0 |
| `decision` Prompt 静态前缀占比 | ~0%（无分层） | >= 25% | >= 20% |

---

## 5. 演进与回滚策略

- **兼容开关**：`settings.run_background_workers`（默认 `True`）保证单容器开发模式开箱即用；生产多副本部署时 API 副本设 `RUN_BACKGROUND_WORKERS=false`，独立运行 `python -m src.worker`。
- **特性开关**：`settings.system1_enabled`（默认 `True`）与 `settings.action_duration_guard_enabled`（默认 `True`）支持按需关闭回退。
- **数据兼容**：本次改造不破坏现有数据库表结构，无需停机迁移；现有 `alembic` 迁移链完全兼容。
