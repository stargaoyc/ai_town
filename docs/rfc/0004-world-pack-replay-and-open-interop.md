# RFC-0004: 声明式 World Pack、2D 地图时间轴回放、行为评测套件与开放互操作

- **状态**: Implemented
- **作者**: AI Town Engineering
- **日期**: 2026-12-15
- **关联文档**: [RFC-0001](0001-event-driven-actor-architecture.md) · [RFC-0002](0002-architecture-closure-and-flagship-polish.md) · [RFC-0003](0003-cognitive-memory-and-efficiency-v3.md)

---

## 1. 背景与目标

在完成四平面架构解耦（RFC-0001/0002）与双时态记忆治理/成本优化/情绪动力学（RFC-0003）之后，本 RFC 聚焦开源社区扩展性、可视化产品体验与智能化质量可验证性，落地五项旗舰级能力：

1. **声明式 World Pack（`configs/actions.yaml` + `WORLD_PACK_DIR`）**：将原本硬编码在 Python 中的动作前置条件与代价规则外置为 Pydantic 严格校验的 YAML 模组（零 `eval()`），社区无需修改后端代码即可发布自定义小镇世界模组。
2. **2D 小镇地图时间轴回放（Time-Travel Replay）**：复用已持久化的 `character_state_history` 与 `world_events`，提供按时间桶降采样的历史回放接口 `GET /api/v1/town/replay` 及前端 `TownReplayBar` 倍速播放器。
3. **睡时认知整合（Sleep-Time Consolidation）**：借鉴 Letta Sleep-Time Compute，利用角色虚拟夜间睡眠窗口以低价 `MODEL_UTILITY` 幂等提炼日终认知备忘并自动更新主要互动对象的 `Relation.notes`。
4. **行为与长程认知评测套件（`scripts/eval_behavior.py`）**：与系统架构基准 `scripts/eval_architecture.py` 组成“系统 + 智能”双评测体系，在零外部依赖下离线量化校验世界事实忠实度、防记忆投毒、双时态冲突消解与情绪惯性。
5. **开放互操作与语音陪伴层（A2A Agent Card + 可插拔 TTS）**：暴露标准 A2A 服务发现端点 `GET /.well-known/agent.json` 与单角色卡片 `/api/v1/characters/{id}/agent-card`，并接通角色卡 `voice_preset` 提供可插拔 OpenAI Audio Speech 兼容 TTS 能力与前端朗读按钮。

---

## 2. 核心实现与设计约束

### 2.1 声明式 World Pack（`src/actions/world_pack.py` + `configs/actions.yaml`）
- `ActionPreconditionSpec` 与 `ActionSpec` 均启用 `ConfigDict(extra="forbid")`，仅允许白名单结构化谓词（`min_stamina` / `max_stamina` / `min_satiety` / `max_satiety` / `min_social_energy` / `min_phone_battery` / `min_money` / `required_items`），彻底杜绝任意表达式注入。
- `resolve_world_pack_paths()` 统一解析 `scenes.yaml`、`world-map.yaml`、`actions.yaml`、`events.yaml`、`resources.yaml`、`prompts/` 与 `characters/`；默认回退仓库根目录 `configs/`，`PromptTemplates` 与 `main.py` / `worker.py` 共用该配置。
- `register_all()` 优先加载 `actions.yaml`，文件缺失时平滑回退内置 Python 构造器，保持零破坏向后兼容。

### 2.2 2D 小镇地图时间轴回放（`api/town.py` + `TownReplayBar.tsx` + `routes/map.tsx`）
- `GET /api/v1/town/replay?hours=24&bucket_minutes=15&max_frames=96` 对 `hours`（1–168）、`bucket_minutes`（5–120）、`max_frames`（1–200）施加边界钳制。
- `build_replay_frames()` 按时间桶聚合角色位置与状态快照，对未发生状态变更的桶位做前向填充（forward-fill），并叠加天气与节日事件标签。
- 前端 `routes/map.tsx` 通过 `TownReplayBar` 在实时态与回放态之间无缝切换，支持 `6h / 24h / 72h` 时间窗、`1x / 2x / 4x` 播放倍速与进度条拖拽，回放态自动禁用快捷调度写入按钮。

### 2.3 睡时认知整合（`src/memory/sleep_consolidation.py` + `configs/prompts/sleep_consolidation.yaml`）
- Prompt 外置于 `configs/prompts/sleep_consolidation.yaml` 并纳入 `REQUIRED_TEMPLATES` 启动期 fail-fast 校验。
- 先检索近 24 小时记忆并确认满足 `len(episodes) >= 3` 后再以 Redis `SET NX EX 48h` 抢占 `(character_id, world_date)` 当日幂等槽；若 LLM 调用、JSON 解析或摘要为空失败，立即释放幂等槽允许同窗口重试。
- 整合产物以 `trust_level="agent_observed"` 写入 `[睡前整理 YYYY-MM-DD]` 情景记忆，并在存在高频互动对象时单向更新 `RelationGraph.update_on_interaction(..., delta_ab=0, delta_ba=0, notes_ab=partner_note)`。

### 2.4 行为与长程认知评测（`scripts/eval_behavior.py`）
- 覆盖 4 大维度共 15 项离线确定性检查：
  1. `World Fact & Action Pack Fidelity`
  2. `Outbound Safety & Memory Admission`
  3. `Bi-Temporal Memory Resolution`
  4. `Emotion Inertia & Social Dynamics`
- 支持 `--json` 与 `--output <markdown>` 输出，任一用例失败以非零退出码返回，可直接接入 CI。

### 2.5 A2A 开放互操作与可插拔 TTS（`src/api/interop.py` + `src/voice/tts.py`）
- `GET /.well-known/agent.json`（非 `/api/` 路径天然公开只读）与 `GET /api/v1/characters/{id}/agent-card` 输出标准 A2A Agent Card（含能力矩阵、流式端点与角色技能目录）。
- `TTSProvider` 协议默认返回 `DisabledTTSProvider`（零外部请求）；配置 `TTS_PROVIDER=openai` 后自动使用 `OpenAICompatibleTTSProvider` 对接 OpenAI / Fish-Speech / Kokoro / Edge-TTS 兼容网关。
- `GET /api/v1/voice/status` 加入公开只读前缀供前端探测可用性；`POST /api/v1/characters/{id}/speak` 受登录鉴权与 `30/min` 限流保护；前端 `useSpeechPlayer` 在播放结束或卸载时自动调用 `URL.revokeObjectURL` 避免内存泄漏。

---

## 3. 验证与回归测试

- `packages/backend/tests/test_world_pack_and_interop.py`：覆盖声明式 World Pack 校验/谓词编译、TTS 适配器与 `/speak`、A2A Agent Card 与 `eval_behavior.py`。
- `packages/backend/tests/test_sleep_consolidation_and_replay.py`：覆盖睡时整合幂等槽抢占/失败释放/关系印象更新，以及时间轴回放时间桶前向填充与边界钳制。
- `packages/frontend/src/lib/queries.test.ts`：覆盖 `townReplay` 与 `voiceStatus` Query Key 契约。
