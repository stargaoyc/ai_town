# RFC-0006: 核心大文件模块化拆解、冷启动世界羁绊、慢变量人格成长与双视角体验升级

- **状态**: Implemented
- **作者**: AI Town Engineering
- **日期**: 2026-12-15
- **关联文档**: [RFC-0001](0001-event-driven-actor-architecture.md) · [RFC-0002](0002-architecture-closure-and-flagship-polish.md) · [RFC-0003](0003-cognitive-memory-and-efficiency-v3.md) · [RFC-0004](0004-world-pack-replay-and-open-interop.md) · [RFC-0005](0005-companion-safety-intervention-and-ux.md)

---

## 1. 背景与目标

在完成 RFC-0001～RFC-0005 后，系统已具备四平面解耦、双时态记忆、危机闸门、时间轴回放与远方笔友介入等旗舰底座。本 RFC 聚焦最后两类工程与产品瓶颈：

1. **架构可维护性债务**：核心文件 `tick.py` 与 `onebot.py` 均超过 1,600 行，决策输入拼装、记忆正文构建与 OneBot 纯协议解析逻辑混杂在主状态机内，增加社区贡献者阅读与评审成本。
2. **产品深度与长期陪伴体验缺口**：
   - **冷启动空白期**：首次启动小镇时所有角色关系为空、记忆流与日记皆空，前 20 分钟缺少“活世界”沉浸感；
   - **静态人设无成长**：角色经历长期反思后性格标签永远停留在第 1 天；
   - **记忆置信度与情感资产安全感**：缺乏“待确认 vs 已确认”用户事实区分及一键导出“回忆纪念册”能力；
   - **前端视角混杂**：普通陪伴体验与 28 路由极客运维面板混排在顶部导航；
   - **本地免费模型指引缺失**：缺少 Ollama / LM Studio / vLLM 的 5 行开箱配置模板。

---

## 2. 详细设计

### 2.1 核心大文件模块化拆解（零破坏重构）
- **`src/core/character/decision_builder.py`（新建）**：承接决策 JSON Schema 定义、候选/计划/同场景角色/场景详情格式化、动态耗时钳制、`use_tool` 保留字解析、作息文本组装及成长标签拼装；`tick.py` 保留全部原有符号 re-export。
- **`src/core/character/memory_pipeline.py`（新建）**：承接叙事化记忆正文骨架、重要度情绪加权计算与记忆写入显著性门禁；`tick.py` 保留方法委托兼容所有既有单测。
- **`src/core/character/react.py`（新建）**：承接 `ReactMixin` 工具循环、状态增量暂存与主事务产物落库（双向送礼收礼方 Redis 缓存延后至 PG 提交后刷新，彻底消除回滚幽灵缓存），同时兼容既有测试对 `tick` 模块的 monkeypatch。
- **`src/adapters/onebot_protocol.py`（新建）**：承接 OneBot v11/v12 协议帧解析、去重/派发键生成、@ 提及检测、出站 CQ 码安全净化与多段拆分；`onebot.py` 保留全量 re-export。

### 2.2 冷启动世界羁绊与开篇记忆（`configs/seed_lore.yaml` + `scripts/seed_demo.py`）
- 新增声明式 `configs/seed_lore.yaml`（可随 World Pack 覆盖），定义：
  - `relations`：角色间初始有向关系（如春树↔小春青梅竹马、结衣奈↔富美子咖啡花店邻里、大辅↔阳葵诊所与神社熟人等，含 `strength` 与 `notes`）；
  - `memories`：昨日小镇经历片段（写入 `MemoryEpisode`，`trust_level="agent_observed"`）；
  - `diaries`：各主要角色的开篇日记（写入 `CharacterDiary`，`period="day"`）。
- `scripts/seed_demo.py` 在首次空库导入角色后自动加载 `seed_lore.yaml`，做到启动第 1 分钟关系图谱、记忆流与日记即丰满鲜活。

### 2.3 慢变量人格成长（`reflection_service.py` + `reflection_meta.yaml` + `decision_builder.py` + `messaging/service.py`）
- 扩展 `configs/prompts/reflection_meta.yaml` 允许 `tier=2` 跨期元反思可选输出 `evolved_trait`（一句话成长印记，≤ 24 字）。
- `ReflectionService._maybe_meta_reflect` 在完成元反思落库后，将去重后的成长标签以 FIFO 有界窗口（最多保留 3 条）写入 `characters.traits["evolved_traits"]`，**绝不覆写**核心不可变性格 `personality`。
- `decision_builder.py` 与 `messaging/service.py` 将 `evolved_traits` 自然融入角色性格描述，赋予长期陪伴真实的成长曲线。

### 2.4 记忆置信度、健康“向外推力”与回忆纪念册导出
- **置信度分级（零表迁移，复用 `trust_level VARCHAR(24)`）**：
  - `TrustLevel` 扩展 `USER_TENTATIVE = "user_tentative"` 与 `USER_CONFIRMED = "user_confirmed"`；
  - `PersonMemoryService.update_memory` 对情绪化/推测性短语（如“以后再也不”“讨厌死了”“算了不想”）标记为 `user_tentative`，避免一时气话直接覆写长期偏好；
  - 新增 `PersonMemoryService.confirm_entry(character_id, user_id, entry_id)` 与 `POST /api/v1/characters/{id}/person-memory/entries/{entry_id}/confirm` 供用户一键确认为 `user_confirmed`；前端 `UserMemoryDrawer.tsx` 展示「待确认 / 已确认」徽章与一键确认按钮。
- **健康向外推力（`configs/prompts/chat.yaml`）**：在 `[聊天人格]` 明确当用户提及现实亲友与线下生活时自然欣赏鼓励，不制造排他性依恋。
- **回忆纪念册导出（`GET /api/v1/characters/{id}/keepsake`）**：
  - 校验当前登录用户归属，聚合角色档案、长期印象主档、有效事实条目、与当前用户的近期对话精选及收到的远方礼物记忆；支持 `format=markdown`（默认，带 `Content-Disposition: attachment`）与 `format=json`；
  - 前端聊天页提供「导出纪念册」一键下载按钮。

### 2.5 居民视角 / 导演控制台双模式导航 & 本地免费模型模板
- 前端新建 `src/stores/viewMode.ts`（持久化 `companion | director`），`NavLayout` 顶部提供一键切换：
  - **居民视角**：仅显示「首页 / 小镇 / 居民 / 通知」4 项纯净陪伴入口；
  - **导演控制台**：展开「世界 / 管理 / 设置」全部可观测与运维面板。
- `README.md`、`README_EN.md` 与 `.env.example` 补充 Ollama / LM Studio / vLLM 本地免费模型 5 行零账单配置模板。
