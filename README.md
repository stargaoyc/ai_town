# AI Town — AI小镇陪伴智能体

<p align="center">
  <strong>简体中文</strong> · <strong><a href="README_EN.md">English</a></strong>
</p>

> 由 LLM 驱动的多智能体虚拟小镇。AI 角色拥有独立记忆、反思、规划与社交能力，在持续运行的虚拟世界中自主生活，并可主动通过 Web 与 QQ 与你建立长期陪伴关系。

核心理念：**不做"随叫随到的AI助手"，而是做一群有自己生活的"人"**。用户的每一次对话，都来自角色在小镇中真实经历的事件，而非临时生成的人设文本。角色不仅会在被 @ 时回复，还能读懂群聊上下文、主动找你聊天、把日常经历分享给你——你不在的时候，他们也在认真生活。

---

## 项目特性

| 特性 | 说明 |
|------|------|
| Virtual Actor 与双系统认知 | 每角色独立串行异步邮箱（支持一致性哈希分片），前置动作耗时门控 + System 1 确定性快路径（零 Embedding / 零 LLM）+ System 2 ReAct 深度规划 |
| 世界持续运行 | 统一虚拟时钟推进（30 秒现实节拍），严格遵守虚拟动作耗时，支持社交/世界事件高优先级中断唤醒 |
| 记忆与混合检索 | 角色拥有记忆流（pgvector HNSW + Hybrid RRF 词汇融合 + 引用计数抗衰减）、双层反思、双时态 Person Memory 冲突失效、写前记忆准入防线与睡时认知整合（`sleep_consolidation`） |
| 连续情绪与群体动力学 | 确定性二维连续情绪动力学（Valence-Arousal，零额外 LLM 调用）、非对称双向关系演化、O(1) 社交会话实体、传闻传播、共同经历标记与临时群聚 |
| Transactional Outbox 与拆分部署 | PostgreSQL 18 为单一事实真相源，同事务写 `outbox_events`，经 OutboxRelay + Redis Pub/Sub 跨进程扇出至 API/WS/OneBot 网关，支持 `api` 与独立 `worker` 拆分扩缩容及空闲 Eco 自动降频 |
| 原生 AsyncOpenAI 统一网关 | 零 LangChain 依赖，持久化连接池复用 + 双档位模型路由（`MODEL_CHAT` / 可选 `MODEL_UTILITY`）+ Prefix Cache 友好 Prompt 分层 + 递归 Pydantic Schema 校验 + 按能力隔离的 Lua 原子熔断器 + 跨零点安全预留预算 |
| 声明式 World Pack 与模组化 | 动作规则、前置谓词与世界设定全面 YAML 化（`configs/actions.yaml` + `WORLD_PACK_DIR`，Pydantic `extra="forbid"` 零 `eval()` 校验），无需改代码即可定制新世界模组 |
| 零 Key 演示与双评测体系 | 设置 `LLM_MOCK_ENABLED=true` 免 API Key 本地预览完整闭环；内置离线架构基准（`scripts/eval_architecture.py`）与行为/记忆评测套件（`scripts/eval_behavior.py`） |
| 本地工具与 ReAct | 18 个进程内 async 工具（shop/knowledge/social/world/self_info/media），支持 Redis 动态开关与参数类型/范围/枚举校验 |
| 全链路可观测 | OpenTelemetry GenAI Semantic Conventions 尾采样 + Langfuse + Prometheus + Grafana + Jaeger + Loki |
| 多端触达、流式聊天与可插拔语音 | 支持 Web Dashboard（Token 级流式 WS + SSE `POST /messages/send/stream` + REST 降级 + 角色语音朗读）、QQ（OneBot v11/v12 反向 WS），兼容 OpenAI Audio Speech / Fish-Speech / Kokoro TTS 适配器 |
| 2D 小镇实时画布与时间轴回放 | 内置 SVG 2D 小镇画布（`/map` + `GET /api/v1/town/map` + `GET /api/v1/town/replay`），随昼夜天气动态换肤，支持 6h/24h/72h 历史轨迹倍速回放与快捷调度 |
| 开放互操作（A2A Agent Card） | 暴露标准 `GET /.well-known/agent.json` 与 `/api/v1/characters/{id}/agent-card`，便于外部 Agent 协议发现与互连 |
| 记忆生命周期治理 | 分级保留、压缩归档、向量语义去重、三表向量维度自动同步（含重置待重算标记）与 PG advisory lock 迁移协调 |
| 安全与 RBAC | JWT 与 API Key 同源 RBAC、集中归属校验、Prompt 注入防护与出站过滤、反向代理真实 IP 限流 |
| Docker 一键部署 | 多阶段构建 + Nginx 反代 + Profile 按需启动（核心 / `worker` 拆分 / `observability` / `backup`） |

---

## 技术栈速览

| 层次 | 选型 |
|------|------|
| LLM 统一网关 | 原生 `openai.AsyncOpenAI`（持久化连接池 + 多源冷却降级 + Prefix Caching + 递归 Pydantic Schema） |
| Web 框架 | FastAPI + Uvicorn（`--proxy-headers`） |
| 包管理 | uv |
| 异步驱动 | asyncpg + SQLAlchemy 2.0 |
| ORM 迁移 | alembic（PG advisory lock 协调） |
| 前端 | React 19.2 + TypeScript 7.0 + Vite 8.1 |
| 前端状态 | TanStack Router 1.170 + TanStack Query 5.101 + Zustand 5.0 |
| 前端 Lint | oxlint + oxfmt |
| 前端组件 | 自建 Glassmorphism 组件库 + Tailwind CSS v4 + Framer Motion |
| 主数据库 | PostgreSQL 18 + pgvector (`halfvec`) + JSONB + 分区表（RANGE 月分区 / HASH 16 分区）+ `outbox_events` |
| 缓存与事件总线 | Redis 8.0（热缓存 / Pub/Sub 跨副本扇出 / Streams 队列 / Lua 原子熔断与配额 / 分布式锁） |
| 工具调用 | 本地工具注册表（ToolRegistry，18 个进程内 async 工具，ReAct 循环） |
| 可观测性 | OpenTelemetry + Langfuse 自托管 + Prometheus + Grafana + Jaeger + Loki |

> 数据与状态统一以 **PostgreSQL 18 + pgvector** 为单一事实真相源（详见 [RFC-0001](docs/rfc/0001-event-driven-actor-architecture.md)、[RFC-0002](docs/rfc/0002-architecture-closure-and-flagship-polish.md)、[RFC-0003](docs/rfc/0003-cognitive-memory-and-efficiency-v3.md)、[RFC-0004](docs/rfc/0004-world-pack-replay-and-open-interop.md)、[RFC-0005](docs/rfc/0005-companion-safety-intervention-and-ux.md) 与 [RFC-0006](docs/rfc/0006-modular-decomposition-and-living-world-v4.md)）。主键采用 **UUID v7**（时间有序，索引友好）。

---

## 快速开始

### 环境要求

- **Python 3.13+** / [uv](https://docs.astral.sh/uv/) 包管理器
- **Node.js 22+** / [pnpm](https://pnpm.io/) 11+
- **PostgreSQL 18+**（PG 18 内建 `uuidv7()`），需启用 `vector`（pgvector 向量检索）
- **Redis 8.0+**（缓存、分布式锁、消息队列、实时状态）
- **Embedding 服务**：默认使用本地 Qwen3-Embedding-8B，也可配置 OpenAI 兼容 embedding API
- （可选）一个 OneBot v11/v12 实现，如 [NapCat](https://github.com/NapNeko/NapCatQQ) 或 [Lagrange](https://github.com/LagrangeDev/Lagrange.Core)，用于接入 QQ

### 一键编排（推荐）

```bash
# 0. （最快）30 秒零配置零 API Key 体验（完全独立编排，无需建 .env，自动预导入示例角色）
docker compose -f docker-compose.demo.yml up -d

# 1. 正式部署：复制环境变量配置
cp .env.example .env
#    编辑 .env，至少填写：
#    - POSTGRES_PASSWORD / REDIS_PASSWORD（compose 强制必填）
#    - OPENAI_API_KEY / OPENAI_BASE_URL（LLM 供应商）
#    - EMBEDDING_MODEL_URL / EMBEDDING_MODEL_KEY（embedding 服务）
#    - JWT_SECRET（随机字符串）
#    - LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY（可观测性，见下方）

# 2. 启动完整栈（单进程模式：PG / Redis / 后端 / 前端）
docker compose up -d

# 2b. （可选）API + 独立 Worker 拆分模式（在 .env 设置 RUN_BACKGROUND_WORKERS=false）
docker compose --profile worker up -d

# 3. （可选）启动可观测性栈（Langfuse + Prometheus + Grafana + Jaeger）
docker compose --profile observability up -d

# 4. （可选）离线架构基准与行为认知双评测（无需 PG/Redis/LLM Key）
cd packages/backend
uv run python scripts/eval_architecture.py
uv run python scripts/eval_behavior.py
```

启动成功后：
- 后端 API：http://localhost:8001/docs
- 前端：http://localhost:80
- Langfuse：http://localhost:3001（首次需创建账号 + API Key）
- Grafana：http://localhost:3000
- Jaeger：http://localhost:16686

### 本地开发（裸机启动）

```bash
# 后端
cd packages/backend
uv sync
cp ../../.env.example .env
# 编辑 .env，至少填写 DATABASE_URL / REDIS_URL / OPENAI_API_KEY / JWT_SECRET
alembic upgrade head
uvicorn src.main:app --reload --port 8000

# 前端（新终端）
cd packages/frontend
pnpm install
pnpm dev                         # http://localhost:5173
```

### 使用本地免费模型（Ollama / LM Studio / vLLM）

无需云端 API 费用，只需在 `.env` 中替换以下 5 行即可连接本地 OpenAI 兼容服务（以 Ollama 为例，容器内访问宿主机使用 `host.docker.internal`）：

```bash
OPENAI_API_KEY=ollama
OPENAI_BASE_URL=http://host.docker.internal:11434/v1
MODEL_CHAT=qwen2.5:14b
MODEL_UTILITY=qwen2.5:7b
EMBEDDING_MODEL_URL=http://host.docker.internal:11434/v1
MODEL_EMBEDDING=qwen3-embedding:8b
```

### 自托管 Langfuse 配置

首次启动 observability profile 后：

1. 打开 http://localhost:3001 → 注册账号
2. 登录后创建 Organization 和 Project
3. 进入 Project Settings → API Keys → 生成 `pk-lf-...` 和 `sk-lf-...`
4. 写入 `.env`：
   ```bash
   LANGFUSE_HOST=http://localhost:3001
   LANGFUSE_PUBLIC_KEY=pk-lf-...
   LANGFUSE_SECRET_KEY=sk-lf-...
   ```
5. 重启后端容器：`docker compose up -d --force-recreate backend`

---

## QQ 机器人接入

AI Town 通过 OneBot v11/v12 协议接入 QQ，让角色真正"住进"你的 QQ。以下能力开箱即用：

- **OneBot 反向 WebSocket 接入**：后端在 `/ws/onebot/v12` 暴露 WebSocket 服务端，由 OneBot 实现（NapCat / Lagrange 等）作为客户端主动反连，无需后端暴露公网入口。
- **群聊智能回复**：默认 `ONEBOT_GROUP_AT_ONLY=false`，角色会读取所有群消息，按三层策略决策是否回复；被 @ 时则始终回复。
  > 隐私提示：智能回复模式会将群消息内容发送给所配置的 LLM 服务用于回复决策。若群成员对消息出域敏感，请设为 `ONEBOT_GROUP_AT_ONLY=true`。
- **多段回复**：长回复按段落拆分发送，段间附带打字间隔，单段上限 500 字符。
- **主动分享推送**：角色在 Tick 中产生 `proactiveShareIntent` 时，主动推送分享文案到 QQ。

### 配置示例（`.env`）

```bash
ONEBOT_DEFAULT_CHARACTER_ID=01964000-0000-7000-8000-000000000001
ONEBOT_SELF_ID=123456789
ONEBOT_GROUP_AT_ONLY=false
ONEBOT_GROUP_CHARACTER_MAP={"987654321":"01964000-0000-7000-8000-000000000002"}
```

详见 [消息服务设计](docs/messaging-service.md)。

---

## 文档导航

所有设计文档位于 [`docs/`](docs/) 目录，早期历史草稿与已合并文档见 [`docs/archive/`](docs/archive/README.md)：

### 核心设计

| 文档 | 内容 |
|------|------|
| [总体架构设计](docs/architecture.md) | 四平面架构、真相源契约、核心运行闭环与安全基线 |
| [角色设计](docs/character-design.md) | 角色档案、实时状态、记忆模型、计划系统、关系图谱与角色卡 |
| [小镇设计](docs/town-design.md) | 世界地图、场景清单、移动矩阵、资源系统、节日与微事件 |
| [世界引擎设计](docs/world-engine.md) | World Tick / Character Tick / 演化器链 / 作息 / 动态耗时 |
| [Action 系统设计](docs/action-system.md) | 声明式 `actions.yaml`、候选过滤、事务执行与补偿机制 |
| [记忆系统设计](docs/memory-system.md) | 三层记忆、pgvector Hybrid RRF 检索、反思、睡时整合与双时态 Person Memory |
| [消息服务设计](docs/messaging-service.md) | 多平台接入、流式聊天、无痕模式、主动分享与群聊智能回复 |

### 接口、数据与决策记录

| 文档 | 内容 |
|------|------|
| [数据模型设计](docs/data-model.md) | PostgreSQL 18 表结构、分区策略与索引设计 |
| [API 设计文档](docs/api-spec.md) | RESTful 端点、SSE、WebSocket 协议与 RBAC 矩阵 |
| [配置参考](docs/config-reference.md) | 环境变量与运行时热更新配置完整说明 |
| [架构决策记录（ADR）](docs/adr/README.md) | 关键不可逆决策（PG 18 真相源、Prompt 外置、多源冷却） |
| [演进 RFC（0001–0006）](docs/rfc/0001-event-driven-actor-architecture.md) | 架构演进设计方案与离线基准/行为评测报告 |

### 工程与运维

| 文档 | 内容 |
|------|------|
| [前端设计](docs/frontend-design.md) | React 19 页面架构、双视角体验、实时数据流 |
| [可观测性设计](docs/observability.md) | OTel 尾采样、Prometheus 指标告警、Loki 日志与 Langfuse 追踪 |
| [部署与运维指南](docs/deployment.md) | Docker Compose 编排、拆分部署、生产安全基线与备份恢复 |
| [开发指南](docs/development-guide.md) | 本地开发、代码规范、测试门禁与贡献流程 |

---

## 项目结构

```
ai-town/
├── packages/
│   ├── backend/                # Python 后端（FastAPI + 原生 AsyncOpenAI + Virtual Actor）
│   │   ├── src/
│   │   │   ├── core/           # 统一虚拟时钟 / 世界引擎 / Virtual Actor / System 1 / Outbox 中继
│   │   │   ├── memory/         # 记忆系统（Hybrid RRF、反思、Embedding Worker、O(1) 社交会话、日记）
│   │   │   ├── modules/        # 模块管理器（town/schedule/movement/relation/character）
│   │   │   ├── tools/          # 本地工具注册表（18 个进程内工具，参数校验）
│   │   │   ├── messaging/      # 消息服务（主动分享、事件队列、跨进程 Pub/Sub 订阅、出站过滤）
│   │   │   ├── adapters/       # 平台适配器（OneBot 等）
│   │   │   ├── auth/           # RBAC 权限（JWT + API Key 双模式，集中归属校验）
│   │   │   ├── api/            # FastAPI 路由
│   │   │   ├── services/       # 服务层（WorldService/ActionService/MemoryService 等）
│   │   │   ├── db/             # 数据访问层（models / repositories / embedding_dim_sync / migrations）
│   │   │   ├── cost_control/   # 成本控制（跨零点安全预留预算、分域配额、按能力隔离原子熔断器）
│   │   │   ├── security/       # Prompt 注入防护、启动校验、限流
│   │   │   ├── scheduler/      # 调度器（后台任务 + 保留周期 + 分区管理）
│   │   │   ├── observability/  # OTel + Langfuse + Prometheus 可观测性
│   │   │   ├── voice/          # 可插拔 TTS 语音适配器（OpenAI Audio Speech 协议兼容）
│   │   │   ├── runtime.py      # 运行时依赖容器与进程实例标识
│   │   │   ├── worker.py       # 独立仿真与维护 Worker 入口（python -m src.worker）
│   │   │   └── main.py         # FastAPI 入口（lifespan + 路由聚合）
│   │   ├── alembic/            # 4 个基线化数据库迁移（0001–0004）
│   │   ├── eval_data/          # 检索质量评估标注集
│   │   ├── scripts/            # 运维与评测脚本（eval_architecture / eval_behavior / 迁移协调 / 维度同步）
│   │   ├── Dockerfile          # 多阶段构建（uv + Python 3.13-slim）
│   │   └── tests/              # 测试（单元测试 + 集成测试）
│   ├── frontend/               # React 19 前端
│   │   ├── src/
│   │   │   ├── routes/         # TanStack Router 文件路由
│   │   │   ├── components/     # Glassmorphism 组件 + Framer Motion
│   │   │   └── lib/            # API 客户端 + TanStack Query hooks
│   │   └── Dockerfile          # 多阶段构建（pnpm + Vite → Nginx）
├── docs/                       # 项目文档
├── configs/                    # 配置 YAML（角色卡/场景/地图/事件/Prompt 模板）
├── docker-compose.yml          # 统一编排（基础设施 + 应用 + observability + backup profile）
├── .env.example
├── AGENTS.md                   # AI Coding Agent 入口规范
└── README.md
```

---

## 设计原则

| 原则 | 说明 |
|------|------|
| 状态驱动 | LLM 是决策和生成能力，不是状态真相源；所有状态变更由代码执行 |
| 事实优先 | 所有可追溯事实必须落到行为记录或明确的状态字段中 |
| 闭环演化 | 行为沉淀为记忆 → 记忆影响未来决策 → 形成可追溯的生活轨迹 |
| 模块解耦 | 核心引擎与功能模块分离，模块可独立开关、独立升级 |
| 可观测性 | 埋点即契约，所有关键路径必须有 Trace 覆盖 |

---

## 配置速查

以下为 `.env` 中关键配置项，完整说明见 [配置参考](docs/config-reference.md)。

### LLM 配置

```bash
OPENAI_API_KEY=sk-...                              # OpenAI 兼容 API Key
OPENAI_BASE_URL=https://api.openai.com/v1          # 可指向任何 OpenAI 兼容服务
MODEL_CHAT=gpt-4o-mini                              # 日常对话与深度决策模型
MODEL_UTILITY=                                      # 可选轻量工具模型（留空自动回退 MODEL_CHAT）
WORLD_PACK_DIR=                                     # 自定义声明式 World Pack 目录（留空用 configs/）
IDLE_AUTOPAUSE_MINUTES=0                            # 无人在线自动 Eco 降频阈值（分钟，0=禁用）
TTS_PROVIDER=none                                   # 可插拔 TTS（none / openai，激活角色 voice_preset）
MODEL_IMAGE=agnes-image-2.1-flash                   # 图像生成模型
MODEL_VIDEO=agnes-video-v2.0                        # 视频生成模型
MODEL_EMBEDDING=text-embedding-3-small             # 向量化模型（可切换至 Qwen3-Embedding-8B 等）
EMBEDDING_DIM=2048                                 # 向量维度（默认 2048，与数据库 halfvec 列对齐，上限 4000）
EMBEDDING_MODEL_URL=                               # Embedding 专用 API URL（如 OpenRouter/本地服务）
EMBEDDING_MODEL_KEY=                                # Embedding 专用 API Key
EMBEDDING_PROBE_ENABLED=true                        # 启动时探测 embedding 模型输出维度
LLM_TIMEOUT=30                                     # 单次请求超时（秒）
LLM_MAX_RETRIES=2                                  # 失败重试次数
LLM_DAILY_BUDGET_USD=10.0                          # 全局日预算上限
LLM_FALLBACK_SOURCES=[]                            # 多源 fallback 配置 JSON
```

### 数据库配置

```bash
DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/ai_town
DB_POOL_SIZE=20
DB_MAX_OVERFLOW=10
```

### Redis 配置

```bash
REDIS_URL=redis://localhost:6379/0
```

### 可观测性（Langfuse 自托管）

```bash
LANGFUSE_HOST=http://localhost:3001
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
# 以下三个密钥由 docker compose observability profile 自动读取
LANGFUSE_NEXTAUTH_SECRET=<随机 64 hex>
LANGFUSE_SALT_KEY=<随机 32 hex>
LANGFUSE_ENCRYPTION_KEY=<随机 64 hex>
```

### 社交会话（交互终止防无休止）

```bash
CHAT_WITH_MAX_ROUNDS=2       # 单次 Action 内最多轮数
CHAT_MAX_TURNS=6             # 会话累计轮数硬上限（跨 Tick 延续后递减）
CHAT_IDLE_TICKS=2            # 超时：N 个世界 Tick 无人回应自动结束
```

### 记忆治理

```bash
MEMORY_WRITE_GATE_ENABLED=true       # 显著性门禁：低重要性 action 不写记忆
MEMORY_WRITE_MIN_IMPORTANCE=4        # 记忆写入最低重要性
MEMORY_RETENTION_PERMANENT_IMPORTANCE=7  # 永久保留阈值
MEMORY_RETENTION_INTERVAL_SECONDS=3600   # 治理周期
MEMORY_COMPRESSION_BATCH_LIMIT=5000      # 单周期最大处理条数
```

### 安全

```bash
JWT_SECRET=<随机字符串>
JWT_ALGORITHM=HS256
JWT_EXPIRE_HOURS=24
API_KEY=your-api-key                    # 生产环境请改为强密码
API_KEY_ROLE=admin                      # 静态 Key 绑定的 RBAC 角色（可下调至 operator/viewer）
ADMIN_USERNAME=admin
ADMIN_PASSWORD=admin123                 # 生产环境请改为强密码
RBAC_ROLES=                             # 逗号分隔的用户名:角色列表
```

### OneBot QQ 配置

```bash
ONEBOT_DEFAULT_CHARACTER_ID=01964000-...   # 必填
ONEBOT_SELF_ID=123456789
ONEBOT_GROUP_AT_ONLY=false
ONEBOT_GROUP_CHARACTER_MAP={}
ONEBOT_ACCESS_TOKEN=                       # 生产环境建议配置
```

---

## 许可证

AGPLv3