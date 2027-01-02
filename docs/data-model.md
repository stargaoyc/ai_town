# 数据模型设计

> 本文档定义 AI Town 的全部 18 张数据库表结构、ER 关系与索引策略（对应终态迁移 `alembic/versions/0001`–`0004`）。所有持久化数据统一存储于 PostgreSQL 18 + pgvector，主键使用 UUID v7（时间有序），时间字段统一 `TIMESTAMPTZ`。

---

## 一、扩展与命名约定

### 1.1 启用扩展

```sql
CREATE EXTENSION IF NOT EXISTS "vector";     -- pgvector 向量检索
-- 注意: PG 18 内建 uuidv7() 生成时间有序 UUID v7，不再使用 uuid-ossp / pg_uuidv7 扩展
```

### 1.2 命名约定

| 项 | 约定 |
|----|------|
| 主键 | `id UUID DEFAULT uuidv7()`（UUID v7，时间有序） |
| 时间戳 | `created_at` / `updated_at TIMESTAMPTZ DEFAULT now()` |
| 业务时间 | `timestamp` / `deadline` / `captured_at` 等统一为 `TIMESTAMPTZ` |
| 软删除 | `deleted_at TIMESTAMPTZ`（按需） |
| 灵活字段 | 用 `JSONB`，不用 `JSON` |
| 数组字段 | 用 `TEXT[]` / `UUID[]` |
| 表名 | 复数蛇形（`characters`、`action_records`） |

### 1.3 主键选型说明

使用 **UUID v7**（RFC 9562）而非 UUID v4：
- UUID v4 完全随机 → B-tree 页分裂严重、缓存局部性差、写入性能衰减；
- UUID v7 前 48 位为毫秒时间戳 → 时间单调递增 → 顺序追加 → 索引友好；
- 后 80 位随机 → 防枚举、分布式可独立生成。

详见 [总体架构设计](architecture.md) 与 [ADR-0004](adr/0004-postgresql-as-source-of-truth.md)。

---

## 二、ER 关系图

```text
┌──────────────────────┐         ┌──────────────────────┐
│  characters          │◀────────│  relations           │
│  (角色定义)          │ char/tgt│  (角色关系, 有向图)  │
└──────────┬───────────┘         └──────────────────────┘
           │ 1:N
           ▼
┌──────────────────────┐         ┌──────────────────────┐
│  character_states    │         │  action_records      │
│  (实时权威状态)       │         │  (行为历史, 月分区)   │
└──────────────────────┘         └──────────┬───────────┘
                                            │ 1:N
           ┌──────────────────────┐         ▼
           │  memory_episodes     │◀────────┘
           │  (向量记忆)          │
           │  embedding vector    │
           └──────────┬───────────┘
                      │ 1:N (source)
                      ▼
           ┌──────────────────────┐         ┌──────────────────────┐
           │  reflections         │         │  plans               │
           │  (反思总结)          │         │  (长期规划)          │
           └──────────────────────┘         └──────────────────────┘

┌──────────────────────┐         ┌──────────────────────┐
│  messages            │         │  outbox_events       │
│  (对话历史, 非分区)   │         │  (事务性领域事件)     │
└──────────────────────┘         └──────────────────────┘

┌──────────────────────┐         ┌──────────────────────┐
│  world_events        │         │  world_snapshots     │
│  (世界变更事件, 差分) │         │  (世界快照, 冷启动)  │
└──────────────────────┘         └──────────────────────┘
```

---

## 三、表结构 DDL

### 3.1 characters（角色定义）

```sql
CREATE TABLE characters (
    id            UUID PRIMARY KEY DEFAULT uuidv7(),
    name          TEXT NOT NULL,
    age           INT,
    occupation    TEXT,
    traits        JSONB,                                    -- 自定义属性（含 personality，ORM 层 default={}）
    backstory     TEXT,
    avatar_url    TEXT,
    voice_preset  TEXT,
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,            -- 是否参与世界运行
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()        -- 触发器自动维护
);

CREATE INDEX idx_characters_traits    ON characters USING gin (traits jsonb_path_ops);
CREATE INDEX idx_characters_active    ON characters (is_active) WHERE is_active = TRUE;
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | UUID (v7) | 主键，时间有序 |
| `name` | TEXT | 角色名 |
| `age` | INT | 年龄（可空） |
| `occupation` | TEXT | 职业（可空） |
| `traits` | JSONB | 自定义属性（`personality`/`hobby`/`schedule`/`mbti` 等） |
| `backstory` | TEXT | 背景故事（可空） |
| `avatar_url` | TEXT | 头像 URL |
| `voice_preset` | TEXT | 语音预设 |
| `is_active` | BOOLEAN | 是否参与世界运行（true/false） |
| `created_at` | TIMESTAMPTZ | 创建时间 |
| `updated_at` | TIMESTAMPTZ | 更新时间（触发器自动维护） |

> 性格标签统一存储在 `traits.personality`（`list[str]`），不单独建列；`updated_at` 由通用 `update_updated_at()` 触发器维护。

### 3.2 character_states（实时权威状态）

> 自 RFC-0001 起，PostgreSQL `character_states` 为角色实时状态的单一事实真相源；Redis `char:{id}:state` 仅作低延迟热缓存，经 fencing CAS 写回并由 `reconcile.py` 执行 `pg_to_redis` 单向自愈。

```sql
CREATE TABLE character_states (
    character_id      UUID PRIMARY KEY REFERENCES characters(id) ON DELETE CASCADE,
    location          TEXT,                               -- 当前场景 ID
    stamina           INT  NOT NULL DEFAULT 80,           -- 体力 0-100
    satiety           INT  NOT NULL DEFAULT 60,           -- 饱腹度 0-100
    mood              TEXT,                               -- 离散情绪标签（由二维情绪向量映射）
    mood_valence      DOUBLE PRECISION NOT NULL DEFAULT 0.0,   -- 连续效价 [-1.0, 1.0]
    mood_arousal      DOUBLE PRECISION NOT NULL DEFAULT 0.35,  -- 连续唤醒度 [0.0, 1.0]
    money             INT  NOT NULL DEFAULT 500,          -- 金钱
    inventory         JSONB,                              -- 物品栏（ORM 层 default={}）
    current_action    JSONB,                              -- 当前动作 {action_id, params, end_time, virtual_end_time}
    action_ends_at    TIMESTAMPTZ,                        -- 当前动作虚拟结束时间
    phone_battery     INT  NOT NULL DEFAULT 75,           -- 手机电量 0-100
    social_energy     INT  NOT NULL DEFAULT 60,           -- 社交能量 0-100
    version           INT  NOT NULL DEFAULT 1,            -- 乐观锁版本号
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()  -- 触发器自动维护
) WITH (fillfactor = 85);

-- 启动时: SELECT * FROM character_states; → 灌入 Redis
-- 更新时: ... SET version = version + 1 WHERE version = :old_version
-- fillfactor=85 + autovacuum (0.05 / 0.02) 支持高频原地 HOT 更新
```

#### 3.2.1 character_state_history（状态趋势历史，按月分区）

```sql
CREATE TABLE character_state_history (
    id            UUID NOT NULL DEFAULT uuidv7(),
    character_id  UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    location      VARCHAR(50),
    stamina       INTEGER,
    satiety       INTEGER,
    mood          VARCHAR(20),
    money         INTEGER,
    phone_battery INTEGER,
    social_energy INTEGER,
    recorded_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (id, recorded_at)
) PARTITION BY RANGE (recorded_at);
-- 含月度分区与 character_state_history_default 兜底分区，供 2D 地图时间轴回放使用
```

### 3.3 action_records（行为历史，按月分区）

```sql
CREATE TABLE action_records (
    id                 UUID NOT NULL DEFAULT uuidv7(),
    character_id       UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    action_id          TEXT,
    action_name        TEXT,
    params             JSONB,
    reason             TEXT,
    result             TEXT,
    duration_minutes   INT,
    location           TEXT,
    related_characters UUID[] NOT NULL DEFAULT '{}',
    timestamp          TIMESTAMPTZ NOT NULL DEFAULT now(), -- 执行时间（分区键）
    PRIMARY KEY (id, timestamp)
) PARTITION BY RANGE (timestamp);

-- 每月一个分区 (示例: 2026-07)
CREATE TABLE action_records_2026_07 PARTITION OF action_records
    FOR VALUES FROM ('2026-07-01') TO ('2026-08-01');

-- 默认兜底分区（0001_core_world_characters）：防跨月未开调度器时写入失败；
-- 超期散行由 partition_scheduler.drop_old_partitions() 统一清理
CREATE TABLE action_records_default PARTITION OF action_records DEFAULT;
-- 月度分区预创建由 pre_create_partitions() 函数自动处理（建库时预建未来 6 个月）

CREATE INDEX idx_ar_char_time   ON action_records (character_id, timestamp DESC);
CREATE INDEX idx_ar_action      ON action_records (action_id);
CREATE INDEX idx_ar_params      ON action_records USING gin (params jsonb_path_ops);
```

### 3.4 memory_episodes（情景记忆，16 HASH 分区 + pgvector）

> 按 `character_id` 分为 16 个 HASH 子分区（`MODULUS 16`），父表创建 `halfvec` HNSW 索引并自动传播到各子分区。查询带 `WHERE character_id = :cid` 时触发分区裁剪，只在单分区子图内检索，避免全局 HNSW 后过滤导致的召回率下降；`character_id` 带外键 `ON DELETE CASCADE`。

```sql
CREATE TABLE memory_episodes (
    id                 UUID NOT NULL DEFAULT uuidv7(),
    character_id       UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    content            TEXT NOT NULL,
    embedding          halfvec(2048),                       -- 默认 2048，与 EMBEDDING_DIM 自动同步（上限 4000）
    importance         INT  NOT NULL DEFAULT 5 CHECK (importance BETWEEN 1 AND 10),
    timestamp          TIMESTAMPTZ NOT NULL DEFAULT now(),
    event_time         TIMESTAMPTZ,                         -- 事件实际发生时间（双时态）
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),  -- 归档计龄基准时间
    action_id          VARCHAR(100),
    location           VARCHAR(50),
    related_characters UUID[] NOT NULL DEFAULT ARRAY[]::UUID[],
    is_reflected       BOOLEAN NOT NULL DEFAULT FALSE,
    is_duplicate       BOOLEAN NOT NULL DEFAULT FALSE,      -- 改写式语义去重标记（余弦 >= 0.95）
    materialized       BOOLEAN NOT NULL DEFAULT FALSE,      -- 向量是否已异步生成
    fail_count         INT  NOT NULL DEFAULT 0,             -- 向量化失败计数（达 5 熔断）
    last_error         TEXT,
    next_retry_at      TIMESTAMPTZ,                         -- DB Lease 租约与指数退避重试时刻
    source_type        VARCHAR(20) NOT NULL DEFAULT 'action'
                       CHECK (source_type IN ('action','conversation','reflection','event','gossip','archive')),
    trust_level        VARCHAR(24) NOT NULL DEFAULT 'agent_observed',
    access_count       INTEGER NOT NULL DEFAULT 0,          -- 召回热度计数（抗衰减）
    last_accessed_at   TIMESTAMPTZ,
    PRIMARY KEY (id, character_id)
) PARTITION BY HASH (character_id);

CREATE INDEX idx_mem_content_fts ON memory_episodes USING gin (to_tsvector('simple', content));

-- 16 个 HASH 分区（p00 ~ p15，均配 autovacuum 0.05 / 0.02；追加写为主不设 fillfactor）
CREATE TABLE memory_episodes_p00 PARTITION OF memory_episodes FOR VALUES WITH (MODULUS 16, REMAINDER 0);
CREATE TABLE memory_episodes_p01 PARTITION OF memory_episodes FOR VALUES WITH (MODULUS 16, REMAINDER 1);
-- ... p02 ~ p15 同理

CREATE INDEX idx_mem_embedding_hnsw ON memory_episodes
    USING hnsw (embedding halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 128);

CREATE INDEX idx_mem_char_time ON memory_episodes (character_id, timestamp DESC);
CREATE INDEX idx_mem_char_imp  ON memory_episodes (character_id, importance);
CREATE INDEX idx_mem_related   ON memory_episodes USING gin (related_characters);
CREATE INDEX idx_mem_unreflected ON memory_episodes (character_id) WHERE is_reflected = FALSE;
CREATE INDEX idx_mem_unmaterialized ON memory_episodes (timestamp)
    WHERE materialized = FALSE AND fail_count < 5;
CREATE INDEX idx_mem_retention ON memory_episodes (importance, timestamp)
    WHERE importance <= 6;

-- 查询时事务内调优（防污染连接池）：
-- SET LOCAL hnsw.ef_search = 100;
```

| 字段 | 变更 | 说明 |
|------|------|------|
| `character_id` | 保留 FK | 外键 `REFERENCES characters(id) ON DELETE CASCADE`，PG 11+ 支持分区表引用非分区表（v4 修复 v3 误判） |
| `embedding` | 改为 nullable | `materialized=false` 时为 NULL |
| `materialized` | **新增** | embedding 是否已生成（异步 worker 处理） |
| `PRIMARY KEY` | 改为复合 | `(id, character_id)` 分区表要求 |

> **异步 embedding**：记忆写入时 `materialized=false, embedding=NULL`，不阻塞 Tick 循环。后台 [EmbeddingWorker](../packages/backend/src/memory/embedding_worker.py) 批量拉取并生成向量。

### 3.5 reflections（两层认知反思 + HNSW 向量索引）

```sql
CREATE TABLE reflections (
    id                    UUID PRIMARY KEY DEFAULT uuidv7(),
    character_id          UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    content               TEXT NOT NULL,
    tier                  INTEGER NOT NULL DEFAULT 1,         -- 1=批次主题反思，2=跨期元反思
    importance            INTEGER NOT NULL DEFAULT 5,
    source_reflection_ids JSONB,                              -- tier=2 来源的 tier=1 反思 ID 列表
    embedding             halfvec(2048),                      -- 与 EMBEDDING_DIM 自动同步
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_refl_char_time ON reflections (character_id, created_at DESC);
CREATE INDEX idx_reflections_embedding ON reflections
    USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 128);
```

#### 3.5.1 reflection_sources（反思来源中间表）

> 通过复合外键 `(memory_id, memory_character_id)` 引用分区表 `memory_episodes(id, character_id) ON DELETE CASCADE`，保证参照完整性。

```sql
CREATE TABLE reflection_sources (
    reflection_id        UUID NOT NULL REFERENCES reflections(id) ON DELETE CASCADE,
    memory_id            UUID NOT NULL,                    -- memory_episodes.id
    memory_character_id  UUID NOT NULL,                    -- memory_episodes.character_id（分区键）
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (reflection_id, memory_id, memory_character_id),
    -- 复合外键：引用分区表 memory_episodes 的完整主键
    FOREIGN KEY (memory_id, memory_character_id)
        REFERENCES memory_episodes(id, character_id) ON DELETE CASCADE
);

CREATE INDEX idx_refl_sources_memory ON reflection_sources (memory_id, memory_character_id);
```

### 3.6 plans（长期/短期/当日计划与对话承诺）

```sql
CREATE TABLE plans (
    id             UUID PRIMARY KEY DEFAULT uuidv7(),
    character_id   UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    type           VARCHAR(20) NOT NULL,                 -- long_term / short_term / daily
    title          VARCHAR(200) NOT NULL,
    description    TEXT,
    reason         TEXT,
    status         VARCHAR(20) NOT NULL DEFAULT 'active', -- active / completed / abandoned / expired
    priority       INTEGER NOT NULL DEFAULT 3,           -- 1-5
    deadline       TIMESTAMPTZ,
    plan_date      DATE,                                 -- daily 计划幂等日期键
    progress       INTEGER NOT NULL DEFAULT 0,           -- 0-100
    extend_count   INTEGER NOT NULL DEFAULT 0,
    source_user_id VARCHAR(100),                         -- 对话承诺来源用户 ID
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_plans_char_status ON plans (character_id, status);
CREATE UNIQUE INDEX uq_plans_daily_char_date
    ON plans (character_id, plan_date, title) WHERE type = 'daily' AND plan_date IS NOT NULL;
CREATE INDEX idx_plans_source_user
    ON plans (character_id, source_user_id) WHERE source_user_id IS NOT NULL;
```

#### 3.6.1 character_facts（双时态世界与邻里语义事实账本）

```sql
CREATE TABLE character_facts (
    id                  UUID PRIMARY KEY DEFAULT uuidv7(),
    character_id        UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    subject             VARCHAR(80) NOT NULL,
    predicate           VARCHAR(60) NOT NULL,
    content             TEXT NOT NULL,
    trust_level         VARCHAR(24) NOT NULL DEFAULT 'agent_observed',
    source_character_id UUID REFERENCES characters(id) ON DELETE SET NULL,
    valid_from          TIMESTAMPTZ NOT NULL DEFAULT now(),
    invalidated_at      TIMESTAMPTZ,
    superseded_by       UUID,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_char_facts_active
    ON character_facts (character_id, subject, valid_from DESC) WHERE invalidated_at IS NULL;
```

### 3.7 relations（角色关系）

> 有向图：双向关系需两条记录（A→B 和 B→A）。`strength` 范围 0-100，配合 `relationship_type` 描述关系层级。

```sql
CREATE TABLE relations (
    character_id        UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    target_id           UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    strength            INT  NOT NULL DEFAULT 20,                 -- 关系强度 0-100
    relationship_type   TEXT NOT NULL DEFAULT 'stranger',         -- stranger/acquaintance/friend/close_friend/best_friend
    last_interaction_at TIMESTAMPTZ,                               -- 最后互动时间（衰减计算）
    notes               TEXT,                                      -- LLM 总结的对该角色的认知
    PRIMARY KEY (character_id, target_id)
);
```

### 3.8 messages（对话历史，非分区表）

> ⚠️ **Phase 3 设计变更（v3 迁移）**：原设计为按月分区表，实际实现改为**非分区表**（方案 B 对齐 ORM）。
> 原因：
> - messages 通过 `conversation_id` 外键引用 conversations，分区表 FK 受限
> - 单表 + (conversation_id, created_at) 复合索引足够支撑查询
> - 单表 3 个月内千万级数据 PostgreSQL B-tree 完全可承载
> - 长期归档由 Phase 4 冷热分离方案处理
>
> 与原设计差异：
> - 取消 `PARTITION BY RANGE (created_at)` 与月度分区
> - 取消 `idx_msg_user_time_cover` / `idx_msg_conv_time_cover` 覆盖索引（非分区表无收益）
> - `role` 字段改名为 `sender`（与 ORM 模型一致，覆盖 user/character/system 三种）
> - `metadata` 字段改名为 `extra_data`（与 ORM 模型一致）
> - 新增 `conversation_id` 外键引用 conversations(id) ON DELETE CASCADE（替代无外键的逻辑概念）
> - 取消 character_id / user_id / platform 字段（提升至 conversations 表）

```sql
CREATE TABLE messages (
    id              UUID PRIMARY KEY DEFAULT uuidv7(),
    conversation_id UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    sender          VARCHAR(20) NOT NULL
                    CHECK (sender IN ('user','character','system')),  -- v4 新增：发送方枚举
    content         TEXT NOT NULL,
    tokens          INT,                                  -- LLM token 消耗（成本追踪）
    cost            NUMERIC(10, 6),                       -- 调用费用 USD（Phase 3.5 熔断依赖）
    extra_data      JSONB,                                -- 附加信息（reply_to/attachments 等）
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 会话时间线查询（核心索引）
CREATE INDEX idx_msg_conv_time ON messages (conversation_id, created_at);
-- 全局最近消息查询（管理面板、监控）
CREATE INDEX idx_msg_created   ON messages (created_at);
```

#### 3.8.1 conversations（会话主表，Phase 3 新增）

> 一个用户与一个角色的对话线程。`context` JSONB 存储压缩后的对话摘要，
> 避免每次拉取全量历史。`last_message_at` 维护会话活跃度。

```sql
CREATE TABLE conversations (
    id              UUID PRIMARY KEY DEFAULT uuidv7(),
    character_id    UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    user_id         VARCHAR(100) NOT NULL,
    platform        VARCHAR(20) NOT NULL
                    CHECK (platform IN ('web','qq','lark','internal')),  -- v4 新增：接入平台枚举
    context         JSONB,                                -- LLM 上下文压缩摘要
    last_message_at TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()    -- v4 新增，触发器自动维护
);

-- v4 变更：唯一约束改为 (user_id, platform, character_id)，允许同一用户在不同平台对同一角色各持一会话
CREATE UNIQUE INDEX idx_conv_user_platform_char ON conversations (user_id, platform, character_id);
-- 按最后消息时间排序活跃会话
CREATE INDEX idx_conv_last_msg         ON conversations (last_message_at DESC);
-- 按 character 查询所有相关会话（角色侧主动分享时使用）
CREATE INDEX idx_conv_char             ON conversations (character_id);
```

### 3.9 工具开关存储说明

本地工具启停状态不建 PG 表，统一持久化在 Redis Hash `tools:enabled`（见 `src/tools/registry.py`），并通过 Pub/Sub 在多副本间实时失效缓存。

### 3.10 world_events（世界变更事件，差分记录）

> **事件溯源 + 定期快照架构（v3 修复）**：
> - `world_events`：差分事件（高频，仅状态变化时写入），每 N Tick 记录各维度变更
> - `world_snapshots`：完整状态快照（低频，每 1000 Tick 存一次），冷启动恢复用
> - 冷启动恢复：加载最新快照 → 回放之后的增量事件 → 恢复状态（启动时间恒定）
>
> ⚠️ **幂等性保证（0006 迁移扩展）**：`UNIQUE(tick_id, event_type, event_key)` 三元组保证同类型多事件（如不同角色入场）各自幂等。
> `add_batch` 使用 `INSERT ... ON CONFLICT DO NOTHING`，服务重启 / Tick 重试时自动跳过已存在事件。

```sql
CREATE TABLE world_events (
    id          UUID PRIMARY KEY DEFAULT uuidv7(),
    tick_id     BIGINT NOT NULL,
    event_type  TEXT NOT NULL,                           -- time/weather/scene/resource/event
    payload     JSONB NOT NULL,                          -- 变更内容（仅差分）
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    event_key   VARCHAR(100) NOT NULL DEFAULT 'default',  -- 0006 新增：同类事件细分键
    UNIQUE (tick_id, event_type, event_key)              -- 幂等约束（0006 扩展）
);

CREATE INDEX idx_world_events_tick        ON world_events (tick_id);
CREATE INDEX idx_world_events_type_time   ON world_events (event_type, created_at DESC);
CREATE INDEX idx_world_events_created_at  ON world_events (created_at);  -- 0014 新增：保留策略 DELETE 范围扫描
```

### 3.11 world_snapshots（世界快照，冷启动恢复）

> 定期存一次完整世界状态快照。冷启动时从最新快照开始，仅回放之后的增量事件。

```sql
CREATE TABLE world_snapshots (
    id             UUID PRIMARY KEY DEFAULT uuidv7(),
    tick_id        BIGINT NOT NULL,                      -- 快照对应的 Tick 序号
    world_time     TIMESTAMPTZ,                          -- 虚拟世界时间
    weather        TEXT,                                 -- 天气状态
    locations      JSONB,                                -- 所有场景状态
    resources      JSONB,                                -- 资源状态
    active_events  JSONB,                                -- 活跃事件列表
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_world_tick ON world_snapshots (tick_id);
```

#### 3.11.1 outbox_events（Transactional Outbox 领域事件表）

```sql
CREATE TABLE outbox_events (
    id             UUID PRIMARY KEY DEFAULT uuidv7(),
    event_type     VARCHAR(80) NOT NULL,
    aggregate_type VARCHAR(50) NOT NULL,
    aggregate_id   VARCHAR(100) NOT NULL,
    payload        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at   TIMESTAMPTZ
);

CREATE INDEX idx_outbox_unpublished ON outbox_events (created_at) WHERE published_at IS NULL;
CREATE INDEX idx_outbox_aggregate   ON outbox_events (aggregate_type, aggregate_id);
```

### 3.12 character_diaries（角色日记）

> 基于一段时间内 `memory_episodes` 生成的叙事性归档，由 `DiaryService` 调用 LLM 生成。不替代 Episode 真相源。

```sql
CREATE TABLE character_diaries (
    id             UUID PRIMARY KEY DEFAULT uuidv7(),
    character_id   UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    period         TEXT NOT NULL,                          -- day / week / month / year
    diary_date     TIMESTAMPTZ NOT NULL,                   -- 日记日期（真实 UTC）
    diary_end_date TIMESTAMPTZ,                            -- 周期结束日期（仅 period != "day"）
    title          TEXT NOT NULL,
    content        TEXT NOT NULL,                          -- 200-500 字
    mood           TEXT DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_diaries_character_date ON character_diaries (character_id, diary_date DESC);
CREATE INDEX idx_diaries_period         ON character_diaries (period);
```

### 3.13 person_memories（角色对用户的记忆）

> 角色视角对单个用户的记忆归档，用于在后续对话中体现「我记得你」。按热度排序展示。

```sql
CREATE TABLE person_memories (
    id                   UUID PRIMARY KEY DEFAULT uuidv7(),
    character_id         UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    user_id              TEXT NOT NULL,                    -- 用户标识
    platform             TEXT DEFAULT 'web',               -- web / qq / discord
    content              TEXT NOT NULL,                    -- 自然语言记忆内容
    heat                 INT NOT NULL DEFAULT 0,           -- 热度（互动越多越高）
    last_interaction_at  TIMESTAMPTZ,                      -- 最后互动时间
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (character_id, user_id) -- platform 不参与唯一性
);

CREATE INDEX idx_person_mem_character_heat ON person_memories (character_id, heat DESC, last_interaction_at DESC);
```

#### 3.13.1 person_memory_entries（双时态用户事实条目与原句溯源）

```sql
CREATE TABLE person_memory_entries (
    id                UUID PRIMARY KEY DEFAULT uuidv7(),
    character_id      UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    user_id           VARCHAR(100) NOT NULL,
    platform          VARCHAR(20) NOT NULL DEFAULT 'web',
    content           TEXT NOT NULL,
    embedding         halfvec(2048),
    compacted         BOOLEAN NOT NULL DEFAULT FALSE,
    valid_from        TIMESTAMPTZ NOT NULL DEFAULT now(),
    invalidated_at    TIMESTAMPTZ,
    superseded_by     UUID,
    trust_level       VARCHAR(24) NOT NULL DEFAULT 'user_claimed',
    source_message_id UUID REFERENCES messages(id) ON DELETE SET NULL,
    source_quote      TEXT,                               -- 不可变原句摘录（最多 160 字）
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_pmem_entries_lookup ON person_memory_entries (character_id, user_id, compacted, created_at DESC);
CREATE INDEX idx_pmem_entries_valid  ON person_memory_entries (character_id, user_id, created_at)
    WHERE compacted = FALSE AND invalidated_at IS NULL;
CREATE INDEX idx_pmem_entries_embedding ON person_memory_entries
    USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 128);
CREATE INDEX idx_pmem_entries_source_msg ON person_memory_entries (source_message_id)
    WHERE source_message_id IS NOT NULL;
```

| event_type | payload 示例 |
|------------|-------------|
| `time` | `{"virtual_time": "2026-07-06T10:30:00", "tick_id": 42}` |
| `weather` | `{"from": "sunny", "to": "rainy"}` |
| `scene` | `{"scene_id": "cafe", "crowdedness": 0.8}` |
| `resource` | `{"resource": "coffee_beans", "delta": -5}` |
| `event` | `{"event_id": "sakura_festival", "action": "start"}` |

---

## 四、索引策略汇总

### 4.1 索引清单

| 检索场景 | 索引 | 说明 |
|----------|------|------|
| 角色按 traits 筛选 | `gin (traits jsonb_path_ops)` | JSONB 路径查询 |
| 角色记忆向量召回 | `hnsw (embedding halfvec_cosine_ops)` | HNSW（`halfvec`），生产首选 |
| 角色内记忆按时间 | `(character_id, timestamp DESC)` | 范围扫描 |
| 未反思记忆查找 | `(character_id) WHERE is_reflected=FALSE` | 部分索引，反思专用 |
| 角色行为历史 | `(character_id, timestamp DESC)` | 分区裁剪 + 索引 |
| 关联角色反查 | `gin (related_characters)` | 数组成员查询 |
| 关系图遍历 | `(character_id)` PK + `(target_id)` 查询 | 双向查询（双向关系需两条记录） |
| 消息会话拉取 | `(conversation_id, created_at)` | 多轮对话上下文 |
| 消息时间扫描 | `btree (created_at)` | 非分区单表，B-tree 足够支撑时间范围扫描（不使用 BRIN） |

### 4.2 索引设计原则

1. **主键索引**：UUID v7 时间有序，B-tree 顺序追加，无碎片化；
2. **复合索引字段顺序**：等值查询字段在前，范围查询字段在后；
3. **部分索引**：高频过滤条件用 `WHERE` 缩小索引体积（如 `WHERE enabled=TRUE`、`WHERE is_reflected=FALSE`）；
4. **GIN 索引**：JSONB、数组、全文检索场景；
5. **不使用 BRIN 索引**：按月范围分区已通过分区裁剪限制扫描范围，BRIN 在单月千万级以内数据无收益，反而增加写入维护开销；
6. **HNSW 索引**：向量检索，优于 IVFFlat（无需训练、增量友好）。

---

## 五、向量检索 SQL 范式

### 5.1 基础 Top-K 检索

```sql
SELECT id, content, importance, timestamp,
       1 - (embedding <=> :q_vec) AS sim_score
FROM memory_episodes
WHERE character_id = :cid
ORDER BY embedding <=> :q_vec
LIMIT :top_k;
```

### 5.2 混合检索（向量 + 时间衰减 + 重要度）

```sql
WITH candidates AS (
    SELECT id, content, importance, timestamp,
           1 - (embedding <=> :q_vec) AS sim_score
    FROM memory_episodes
    WHERE character_id = :cid
    ORDER BY embedding <=> :q_vec
    LIMIT :top_k * 3
)
SELECT id, content,
       (sim_score * 0.6 + importance * 0.25)
       * (0.25 + 0.75 * exp(-GREATEST(0, EXTRACT(EPOCH FROM (now() - timestamp)) / 86400.0) / 30.0)) AS final_score
FROM candidates
ORDER BY final_score DESC
LIMIT :top_k;
```

> **评分公式说明**（`memory_repo.py` `_HYBRID_SCORE_SQL` 单一真相源）：`final_score = (sim_score × 0.6 + importance × 0.25) × (0.25 + 0.75 × e^(−天数/30))`。`importance` 权重 0.25（审查记忆-03），指数衰减设 25% 下限，`GREATEST(0, ·)` 钳制时钟回拨。

### 5.3 反思层向量检索

`reflections` 表具备 `embedding halfvec(2048)` 列与 `idx_reflections_embedding` HNSW 索引（见 `0002_memory_and_cognition`），反思保存时生成向量，决策感知阶段优先按当前情境做语义召回（元反思 `tier = 2` 优先），不足时按时间倒序补齐：

```sql
SELECT id, content, tier, importance
FROM reflections
WHERE character_id = :cid AND embedding IS NOT NULL
ORDER BY tier DESC, embedding <=> :q_vec
LIMIT 5;
```

### 5.4 HNSW 查询时调优与四信号 RRF

```sql
-- 事务级调整搜索宽度（SET LOCAL 避免污染连接池），候选池放大至 top_k * 4
SET LOCAL hnsw.ef_search = 100;
SELECT ... FROM memory_episodes WHERE character_id = :cid ORDER BY embedding <=> :q_vec LIMIT :top_k * 4;
```

应用层 `src/db/repositories/memory_search.py` 在 SQL 混合打分（含 `LN(1 + access_count)` 召回抗衰减）之上叠加 1-hop 同场邻里 GIN 补充召回、词法二元组重叠与 RRF（$k = 60$）重排。

---

## 六、分区表维护

### 6.1 滚动新建分区

`action_records` 按月分区，需预创建未来 12 个月分区（`messages` 已改为非分区表，无需滚动新建分区）：

```sql
-- 示例: 预创建 2026-08 分区
CREATE TABLE action_records_2026_08 PARTITION OF action_records
    FOR VALUES FROM ('2026-08-01') TO ('2026-09-01');
```

### 6.2 自动化方案

| 方案 | 说明 |
|------|------|
| `pg_cron` 扩展 | 每月 1 日定时执行 `SELECT pre_create_partitions(3)` |
| 应用层定时任务 | Python `apscheduler` 每月 25 日预创建下月分区并回收超期分区（`PARTITION_SCHEDULER_ENABLED=true` 启用） |
| DEFAULT 兜底分区 | `action_records_default` 与 `character_state_history_default` 作为安全兜底，超期散行由 `drop_old_partitions()` 自动清理 |

### 6.3 历史分区归档

- 超过 1 年的分区可 detach 后导出（Parquet 格式）；
- PG 内仅保留近 1 年数据用于在线查询。

```sql
-- 归档旧分区
ALTER TABLE action_records DETACH PARTITION action_records_2025_07;
-- 导出后 DROP
DROP TABLE action_records_2025_07;
```

---

## 七、容量估算

| 表 | 单角色/月增量 | 50 角色年增量 | 说明 |
|----|---------------|---------------|------|
| `action_records` | ~3 万 | ~1800 万 | 按 30s/Tick, 每角色每 Tick 1 条 |
| `memory_episodes` | ~3 万 | ~1800 万 | 与 action_records 1:1 |
| `messages` | 视用户量 | — | 单表承载（非分区，长期由 Phase 4 冷热分离处理） |
| `reflections` | ~50 | ~3 万 | 反思稀疏 |
| `relations` | 稳定 | ~2500 行 | 50 角色两两组合 |

PG 在 HNSW + 分区表下，单表千万级行检索 p95 < 50ms（HNSW 检索 + 过滤）。

---

## 八、ORM 模型示例

### 8.1 SQLAlchemy 2.0 风格

```python
# db/models/memory_episode.py
from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import ForeignKey, String, Integer, Boolean, Index, DateTime, Uuid, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column
from datetime import datetime
from uuid import UUID
from .base import Base

class MemoryEpisode(Base):
    __tablename__ = "memory_episodes"

    id: Mapped[UUID] = mapped_column(
        primary_key=True, server_default=text("uuidv7()")  # PG 18 内建 uuidv7()
    )
    # character_id 外键引用 characters(id) ON DELETE CASCADE
    # PostgreSQL 11+ 支持分区表引用非分区表，角色删除时记忆自动级联清理
    character_id: Mapped[UUID] = mapped_column(
        ForeignKey("characters.id", ondelete="CASCADE"), primary_key=True
    )
    content: Mapped[str] = mapped_column(String)
    embedding: Mapped[list[float] | None] = mapped_column(HALFVEC(settings.embedding_dim))  # 维度与 EMBEDDING_DIM 对齐：与 0005 迁移对齐
    importance: Mapped[int] = mapped_column(Integer, default=5)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    action_id: Mapped[str | None]
    location: Mapped[str | None]
    related_characters: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid), default=list)
    is_reflected: Mapped[bool] = mapped_column(Boolean, default=False)
    materialized: Mapped[bool] = mapped_column(Boolean, default=False)
    source_type: Mapped[str] = mapped_column(String, default="action")

    __table_args__ = (
        Index("idx_mem_char_time", "character_id", timestamp.desc()),
        Index("idx_mem_unreflected", "character_id")
            .where(is_reflected == False),               # 部分索引
        # HNSW 索引通过 alembic 迁移用 raw SQL 创建
    )
```

### 8.2 alembic 创建 HNSW 索引与扩展

HNSW 索引不能通过 ORM `Index` 自动生成，需在 alembic 升级脚本中用 `op.execute()` 写原生 SQL（PG 18 内建 `uuidv7()`，无需创建扩展）：

```python
# migrations/versions/xxxx_init.py
def upgrade():
    # 1. 扩展
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")

    # 2. 建表 (使用 uuidv7() 默认值)
    op.create_table(
        "memory_episodes",
        sa.Column("id", sa.UUID, primary_key=True,
                  server_default=sa.text("uuidv7()")),
        # ... 其他字段 ...
    )

    # 3. HNSW 向量索引（父表创建，自动传播到所有子分区）
    op.execute(
        "CREATE INDEX idx_mem_embedding_hnsw ON memory_episodes "
        "USING hnsw (embedding halfvec_cosine_ops) "
        "WITH (m = 16, ef_construction = 128);"
    )

    # 4. 部分索引
    op.execute(
        "CREATE INDEX idx_mem_unreflected ON memory_episodes (character_id) "
        "WHERE is_reflected = FALSE;"
    )

def downgrade():
    op.execute("DROP INDEX IF EXISTS idx_mem_embedding_hnsw;")
    op.execute("DROP INDEX IF EXISTS idx_mem_unreflected;")
    op.drop_table("memory_episodes")
```

---

## 九、相关文档

| 主题 | 文档 |
|------|------|
| 架构决策（UUID v7 / HNSW / 连接池） | [architecture.md](architecture.md) |
| 记忆系统 | [memory-system.md](memory-system.md) |
| 开发指南（Repository 模式） | [development-guide.md](development-guide.md) |
