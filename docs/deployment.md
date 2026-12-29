# 部署与运维指南

本文档整合了容器编排、生产安全基线、拆分部署、备份恢复与故障排查指南。仓库根目录的 `docker-compose.yml` 为生产与开发统一编排真相源，`docker-compose.demo.yml` 为零配置离线体验编排。

## 1. 环境与资源建议

| 项目 | 最低配置 | 推荐配置 |
| --- | --- | --- |
| CPU | 2 核 | 4 核+ |
| 内存 | 4 GB（核心栈） | 8 GB+（含可观测性栈） |
| 磁盘 | 20 GB | 50 GB+ SSD |
| 容器运行时 | Docker 24+ / Compose v2.20+ | 最新稳定版 |

核心容器清单（所有端口默认仅绑定本机回环地址，公网发布请通过前置反向代理/TLS 网关转发）：

| 服务 | 镜像 | 宿主映射端口 | 说明 |
| --- | --- | --- | --- |
| `postgres` | `pgvector/pgvector:pg18` | `5433`（回环） | 主数据库（PG 18 内建 `uuidv7()` + pgvector） |
| `redis` | `redis:8-alpine` | `6379`（回环） | 热缓存、分布式锁、限流、熔断与事件总线（AOF + 密码认证 + `noeviction`） |
| `backend` | `packages/backend/Dockerfile` | `8001`（回环） | FastAPI API 服务（容器内 8000；非 root 用户 `aitown`） |
| `worker` | `packages/backend/Dockerfile` | 内网 `8001`（`/metrics`） | 独立仿真与维护进程（`--profile worker`） |
| `frontend` | `packages/frontend/Dockerfile` | `80`（回环） | Vite 产物 + Nginx 反代（容器内非 root 监听 8080；`/metrics` 对外 404） |
| `db-backup` / `redis-backup` | `pgvector:pg18` / `redis:8-alpine` | 无 | PG `-Fc` 与 Redis RDB 定时备份（`--profile backup`） |
| `prometheus` / `alertmanager` / `loki` / `jaeger` / `otel-collector` / `alloy` / `grafana` / `langfuse-*` | 见 `docker-compose.yml` | 均绑回环 | 可观测性栈（`--profile observability`） |

## 2. 快速启动

### 2.1 零配置离线体验（30 秒预览）

无需创建 `.env` 或提供 LLM API Key，自动导入示例角色并启用确定性 Mock 响应：

```bash
docker compose -f docker-compose.demo.yml up -d
```

访问 `http://localhost:80`（导演账号 `admin / admin123`，居民陪伴账号 `resident / resident123`，亦支持页面一键访客试玩）。该文件内置固定凭据，严禁用于公网部署。

### 2.2 正式单机部署

```bash
cp .env.example .env
```

编辑 `.env`，至少填写以下变量（`POSTGRES_PASSWORD` 与 `REDIS_PASSWORD` 由 Compose `${VAR:?}` 强制校验，缺失即拒绝启动；`REDIS_PASSWORD` 请使用 hex 等不含 `@:/#?` 的字符）：

```bash
POSTGRES_PASSWORD=<openssl rand -hex 24>
REDIS_PASSWORD=<openssl rand -hex 24>
JWT_SECRET=<openssl rand -hex 32>
OPENAI_API_KEY=<你的 API Key，本地 Ollama 可填 ollama>
OPENAI_BASE_URL=https://api.openai.com/v1
MODEL_CHAT=gpt-4o-mini
MODEL_EMBEDDING=text-embedding-3-small
```

启动核心栈（中国大陆网络构建可在 `.env` 设置 `USE_CN_MIRROR=true`）：

```bash
docker compose up -d
```

后端容器入口脚本 `docker-entrypoint.sh` 默认通过 PostgreSQL advisory lock（`scripts/migrate_with_lock.py`）协调执行 `alembic upgrade head`，并发启动多副本时不会产生 DDL 竞态。

### 2.3 API 与 Worker 拆分部署

适合多副本水平扩展 API 网关、将世界仿真与维护循环集中至分片 Worker 的场景：

1. 在 `.env` 中设置 `RUN_BACKGROUND_WORKERS=false`（禁用 API 副本内的后台循环）；
2. 多 API 副本部署时，附加副本可设 `RUN_MIGRATIONS=0`；
3. 启动核心栈与独立 Worker：

```bash
docker compose --profile worker up -d
```

多 Worker 分片扩展时，为每个分片设置 `SIMULATION_SHARD_INDEX`（`0..N-1`）与 `SIMULATION_SHARD_TOTAL=N`。集群级单例任务（`WorldEngine`、日记、每日计划、保留清理、对账）仅在 0 号主分片运行。

### 2.4 按需启用备份与可观测性

```bash
# 定时备份 PostgreSQL 与 Redis 到 ./data/backups
docker compose --profile backup up -d

# 完整可观测性栈（需先在 .env 配置 GRAFANA_ADMIN_PASSWORD、ALERT_WEBHOOK_TOKEN、LANGFUSE_* 密钥，
# 并将 OTEL_ENDPOINT 设为 http://otel-collector:4318）
docker compose --profile observability up -d
```

## 3. 生产安全基线

公网暴露前必须核对以下各项（另见 [SECURITY.md](../SECURITY.md)）：

1. 设置 `ENVIRONMENT=production`，激活启动期安全 fail-fast 检查（拒绝默认弱密码、默认 `JWT_SECRET`/`API_KEY`、空或含 `*` 的 `CORS_ORIGINS` 及缺失的 `ONEBOT_ACCESS_TOKEN`）。
2. 配置明确的 `CORS_ORIGINS`（例如 `https://town.example.com`），并在上游反代终结 TLS。
3. 保持 Uvicorn `--proxy-headers` 仅信任内网反代网段（默认 `FORWARDED_ALLOW_IPS` 覆盖本机回环与 RFC1918 私网），防止公网直连伪造 `X-Forwarded-For` 绕过限流。
4. 保持 `/metrics` 不对外网开放（`packages/frontend/nginx.conf` 已默认对 `/metrics` 返回 404）。

## 4. 备份与灾难恢复

`--profile backup` 启动的两个定时任务默认每 6 小时备份一次、保留 14 天，写临时 `.part` 后原子改名，失败自动清理半成品：

- **PostgreSQL 恢复**：
  ```bash
  pg_restore --jobs=4 --clean --if-exists --dbname="postgresql://ai_town:<PASSWORD>@localhost:5433/ai_town" ./data/backups/ai_town_<timestamp>.dump
  ```
- **Redis 恢复与冷启动自愈**：
  - 可用 `.rdb` 覆盖 `./data/redis/dump.rdb` 后重启 Redis；
  - 即使 Redis 数据完全丢失，由于 PostgreSQL 18 是单一事实真相源，直接启动后端也会经 `rehydrate_states()` 自动从 PG 回灌全部角色热态、最新世界快照与场景占用索引。
- **恢复演练脚本**：`packages/backend/scripts/cold_start_drill.py` 与 `packages/backend/scripts/restore_drill.sh`。

> `./data/backups` 位于宿主机本地盘，生产环境请定期将该目录同步至对象存储或异机存储。

## 5. 常见运维操作

- **检查服务健康**：`curl -s http://localhost:8001/health | python -m json.tool`
- **手工释放残留世界锁**（通常由 30s TTL 自动恢复，仅紧急排查用）：`docker compose exec backend python -m scripts.clear_redis_lock`
- **更换 Embedding 模型维度**：修改 `.env` 中的 `EMBEDDING_DIM` 后重启后端；承载 Worker 的主实例会在 advisory lock 保护下自动执行 `sync_embedding_dim()` 重建列与 HNSW 索引并重排待向量化记忆。
- **个人自托管降本**：配置轻量 `MODEL_UTILITY`、设置 `IDLE_AUTOPAUSE_MINUTES=30` 开启空闲 Eco 自动降频，或切换 `WORLD_CLOCK_MODE=realtime` 同步现实作息。
