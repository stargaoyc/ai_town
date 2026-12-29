# API 设计文档

本文档概述 AI Town 后端对外暴露的 HTTP、SSE 与 WebSocket 接口契约。精确字段类型以自动导出的 OpenAPI 规范 `packages/backend/openapi.json` 及前端生成类型 `packages/frontend/src/types/api-generated.d.ts` 为唯一真相源。

> 本地运行后端后，可在 `http://localhost:8001/docs`（裸机 `http://localhost:8000/docs`）查看交互式 Swagger UI。

## 1. 通用约定

- **路径前缀**：业务接口统一位于 `/api/v1`；探活 `/health`、Prometheus `/metrics`（对外反代 404）与 A2A 发现 `/.well-known/agent*.json` 位于根路径。
- **响应结构**：直接返回各端点对应的 Pydantic `response_model` JSON 对象（不使用外层 `{code, message}` 包装）；错误统一返回 `{"detail": "...", "trace_id": "..."}`，FastAPI 422 校验错误返回标准 `detail` 数组。
- **鉴权方式**：
  - `Authorization: Bearer <jwt>`（Web 前端与个人客户端，登录后获取）
  - `X-API-Key: <key>`（机器客户端与脚本集成，支持静态配置与 Redis 共享动态 Key）
  - WebSocket 优先经 `Sec-WebSocket-Protocol: bearer, <token>` 传递令牌，避免令牌进入 URL 与访问日志。
- **RBAC 角色**：`viewer`（普通居民陪伴视角，仅可访问本人会话与记忆）、`operator`（只读运维与手动调度）、`admin`（全量读写、配置热更新、角色卡导入删除）。
- **公开只读白名单**（免登录，受每 IP 固定窗口限流）：`GET /api/v1/world`、`GET /api/v1/actions`、`GET /api/v1/town/scenes`、`GET /api/v1/modules`、`GET /api/v1/voice/status`，以及 `GET /health`、`POST /api/v1/auth/login`、`POST /api/v1/auth/demo-guest`、`POST /api/v1/system/alerts/webhook`（独立 Bearer Token 鉴权）。

## 2. 系统与鉴权

| 方法与路径 | 权限 | 说明 |
| --- | --- | --- |
| `GET /health` | 公开 | 健康检查，返回 Redis 状态、世界 Tick、模块就绪态及是否开启访客试玩 |
| `POST /api/v1/auth/login` | 公开（限流） | 账号密码换取带 RBAC 角色的 JWT（支持 `ADMIN_*` 与 `USER_ACCOUNTS`） |
| `POST /api/v1/auth/demo-guest` | 公开（限流） | 非生产环境一键访客试玩，仅签发最低权限 `viewer` 令牌（生产恒返回 404） |
| `GET /api/v1/auth/me` | 登录 | 返回当前主体 `user_id`、`role` 与 `auth_method` |
| `GET /api/v1/modules` | 公开 | 系统子模块与工具命名空间运行状态 |
| `GET /api/v1/duration/calculate` | 登录 | 按天气、拥挤度、体力与情绪计算动作动态耗时 |
| `POST /api/v1/system/alerts/webhook` | Webhook Token | 接收 Alertmanager 告警回流并记入日志与 `ai_town_alerts_received_total` |

## 3. 世界、小镇实况与社交介入

| 方法与路径 | 权限 | 说明 |
| --- | --- | --- |
| `GET /api/v1/world` | 公开 | 当前虚拟时间、天气、温度、Tick ID 与活跃角色数 |
| `GET /api/v1/world/events` | 公开 | 按 `start_tick` / `end_tick` / `event_type` 查询世界差分事件时间线 |
| `GET /api/v1/world/events/{tick_id}` | 公开 | 查询单个 Tick 的世界事件 |
| `GET /api/v1/actions` | 公开 | 列出全部已注册 Action（源自 `configs/actions.yaml`） |
| `GET /api/v1/actions/{action_id}` | 公开 | 单个 Action 定义详情 |
| `GET /api/v1/town/scenes` | 公开 | 12 处场景静态属性、实时拥挤度与在场角色 |
| `GET /api/v1/town/map` | 登录 | 2D 小镇实况快照（场景、道路矩阵、活跃角色位置/心境/动作与热闻气泡） |
| `GET /api/v1/town/replay` | 登录 | 按 `hours`（6/24/72）聚合时间轴回放帧 |
| `GET /api/v1/town/digest` | 登录 | 今日小镇速报（活跃事件、广场公告、邻里互动、礼物与日记精选） |
| `GET /api/v1/town/recommended-characters` | 登录 | 今日初见推荐（性格互补与熟人引荐，降低冷启动门槛） |
| `GET /api/v1/town/bulletin` | 登录 | 读取中央广场公告板近期条目 |
| `POST /api/v1/town/bulletin` | 登录（限流） | 向广场公告板张贴话题（经注入防护与准入校验并广播唤醒居民） |
| `POST /api/v1/town/gift-drop` | 登录（限流） | 向指定居民邮寄礼物与寄语卡片（写入背包、情绪向量、记忆与语义事实） |

## 4. 角色与记忆

| 方法与路径 | 权限 | 说明 |
| --- | --- | --- |
| `GET /api/v1/characters` | 登录 | 角色列表（`active_only`、`limit`，单次 JOIN 附带实时 `location`/`mood`） |
| `GET /api/v1/characters/{id}` | 登录 | 角色档案与实时状态详情 |
| `GET /api/v1/characters/{id}/nearby` | 登录 | 同场景其他活跃角色及关系强度 |
| `GET /api/v1/characters/{id}/relations` | 登录 | 角色出向关系图谱 |
| `GET /api/v1/characters/{id}/plans` | 登录 | 当前有效计划列表 |
| `GET /api/v1/characters/{id}/reflections` | 登录 | 反思记录（元反思优先） |
| `GET /api/v1/characters/{id}/actions` | 登录 | 行为历史时间线 |
| `GET /api/v1/characters/{id}/state-history` | 登录 | 状态趋势历史快照 |
| `GET /api/v1/characters/{id}/schedule` | 登录 | 指定小时（`0-23`，默认当前虚拟小时）的作息活跃档位 |
| `GET /api/v1/characters/{id}/messages` | 登录（归属校验） | 查询当前用户与角色的对话历史（支持 `limit` 与 `platform`） |
| `POST /api/v1/characters/{id}/move` | `operator` / `admin` | 手动移动角色至目标场景（持锁 + PG CAS + fencing 写缓存） |
| `POST /api/v1/characters/{id}/relations/{target_id}/interact` | `operator` / `admin` | 记录角色间手动互动并更新双向关系 |
| `GET /api/v1/memories/{character_id}` | 登录 | 角色近期非重复情景记忆列表 |
| `GET /api/v1/characters/{id}/diaries` | 登录 | 角色日记列表（支持 `period=day|week|month|year`） |
| `POST /api/v1/characters/{id}/diaries/generate` | `operator` / `admin` | 手动触发指定周期日记生成 |
| `GET /api/v1/characters/{id}/person-memory` | 本人 / 特权 | 查询角色对指定用户的长期印象主档与亲密度 `heat` |
| `DELETE /api/v1/characters/{id}/person-memory` | 本人 / 特权 | 「重新认识」一键清空三层记忆（条目软失效 + 主档清零 + 摘要截断，保留聊天原文） |
| `GET /api/v1/characters/{id}/person-memory/entries` | 本人 / 特权 | 列出当前有效未压缩事实条目（含原句摘录 `source_quote` 与压缩窗口进度） |
| `POST /api/v1/characters/{id}/person-memory/entries/{entry_id}/confirm` | 本人 / 特权 | 确认某条事实，提升为高可信 `user_confirmed` |
| `PUT /api/v1/characters/{id}/person-memory/entries/{entry_id}` | 本人 / 特权 | 原位纠正单条事实（旧条目双时态失效并精准剥离衍生摘要旧句） |
| `DELETE /api/v1/characters/{id}/person-memory/entries/{entry_id}` | 本人 / 特权 | 软失效忘掉单条事实并剥离衍生摘要旧句 |
| `GET /api/v1/characters/{id}/commitments` | 本人 / 特权 | 查询角色与当前用户的对话约定及履约状态 |
| `GET /api/v1/characters/{id}/keepsake` | 本人 / 特权 | 导出回忆纪念册（`format=json|markdown`，自动排除无痕轮次） |
| `GET /api/v1/characters/{id}/person-memory/list` | `operator` / `admin` | 跨用户记忆热度汇总列表 |

## 5. 对话、流式传输、语音与通知

| 方法与路径 | 权限 | 说明 |
| --- | --- | --- |
| `POST /api/v1/messages/send` | 登录（限流） | 同步发送消息并获取回复；支持 `incognito: true` 开启本轮无痕模式 |
| `POST /api/v1/messages/send/stream` | 登录（限流） | SSE 流式发送消息（`event: delta` / `done` / `error`），支持 `incognito` |
| `GET /api/v1/messages/history` | 登录（归属校验） | 按 `conversation_id` 与可选 `before`（ISO 8601 时间游标）分页拉取历史 |
| `GET /api/v1/conversations` | 登录 | 查询当前用户的活跃会话列表 |
| `GET /api/v1/messages/stats` | `operator` / `admin` | 按角色与日期统计消息数、Token 与成本 |
| `GET /api/v1/voice/status` | 公开 | 查询可插拔 TTS 适配器就绪状态 |
| `POST /api/v1/characters/{id}/speak` | 登录（限流） | 按角色 `voice_preset` 合成音频流（需配置 `TTS_PROVIDER=openai`） |
| `GET /api/v1/notifications` | 登录 | 读取本人通知列表与未读数（`limit`、`unread_only`） |
| `POST /api/v1/notifications` | 登录 | 创建站内通知 |
| `PUT /api/v1/notifications/{id}/read` / `read-all` | 登录 | 标记单条或全部通知已读 |
| `DELETE /api/v1/notifications/{id}` / `/notifications` | 登录 | 删除单条或清空全部通知 |
| `GET` / `PUT /api/v1/notifications/preferences` | 登录 | 查询与更新夜间免打扰（Quiet Hours）、按角色静音及自适应退避偏好 |

## 6. 运维管理、工具与互操作

| 方法与路径 | 权限 | 说明 |
| --- | --- | --- |
| `GET /api/v1/admin/status` | `operator` / `admin` | 系统各组件与集群世界时钟状态 |
| `POST /api/v1/admin/tick` | `operator` / `admin` | 强制触发单角色或全部活跃角色 Tick（拆分部署时经事件总线派发至 Worker） |
| `POST /api/v1/admin/world/tick` | `operator` / `admin` | 强制推进一次 World Tick |
| `POST /api/v1/admin/world/reset-time` | `admin` | 重置世界虚拟时间并清空唤醒队列 |
| `GET /api/v1/admin/config` | `operator` / `admin` | 读取全部运行时可热更新配置项 |
| `PUT /api/v1/admin/config` | `admin` | 热更新运行时配置并广播同步至所有副本 |
| `DELETE /api/v1/admin/config/{key}` | `admin` | 重置单个配置项为环境变量默认值 |
| `POST /api/v1/admin/characters/import` / `import-batch` | `admin`（限流） | 导入或批量导入 YAML 角色卡（同名默认仅热更档案，传 `reset_state: true` 重置状态） |
| `DELETE /api/v1/admin/characters/{id}` | `admin` | 级联删除角色及清理 Redis 热缓存 |
| `POST /api/v1/admin/vector-search` | `operator` / `admin` | 调试单角色或跨角色 pgvector 混合检索 |
| `GET /api/v1/admin/logs` / `metrics-detail` / `metrics-prometheus` | `operator` / `admin` | 后端结构化日志、Prometheus 聚合快照（含动作熵/场景基尼等涌现指标）与原始文本指标 |
| `GET /api/v1/admin/onebot/messages` / `proactive-shares` / `world/snapshots` | `operator` / `admin` | QQ 消息流、主动分享历史与世界快照列表 |
| `GET /api/v1/tools/servers` / `servers/health` / `tools` | `operator` / `admin` | 列出本地工具命名空间与启用清单 |
| `PUT /api/v1/tools/servers/{name}/enabled` | `admin` | 动态启停整个工具命名空间并跨副本广播失效缓存 |
| `POST /api/v1/tools/tools/{name}/invoke` | `admin` | 调试调用单个进程内工具（受 `TOOL_TIMEOUT_SECONDS` 超时保护） |
| `GET /.well-known/agent.json` / `agent-card.json` / `/api/v1/characters/{id}/agent-card` | 公开（限流） | A2A 1.0 Agent Card 服务发现端点（需设置 `A2A_ENABLED=true` 开启） |

## 7. WebSocket 端点

| 端点 | 鉴权 | 协议概要 |
| --- | --- | --- |
| `/ws/chat/{character_id}?user_id=<uid>&platform=web` | JWT（`sub == user_id`） | 入站：`{"type":"message","content":"...","incognito":false}` / `{"type":"cancel"}` / `{"type":"ping"}`；出站：`connected`、`reply_start`、`reply_delta`、`reply`、`reply_cancelled`、`share`、`pong`、`error` |
| `/ws/dashboard` | JWT | 每 5 秒推送世界状态、各场景人数与当前用户未读通知数，驱动前端按需刷新缓存 |
| `/ws/onebot/v12` | `ONEBOT_ACCESS_TOKEN`（生产强制） | OneBot v11/v12 反向 WebSocket 服务端，入站事件先落 Redis Streams 队列再消费 |

## 8. 契约同步守卫

修改后端路由或 `response_model` 后必须重新导出 OpenAPI 与前端类型，CI 会对两者执行 `git diff --exit-code` 强校验：

```bash
cd packages/backend && uv run python scripts/export_openapi.py
cd packages/frontend && pnpm run gen:api
```
