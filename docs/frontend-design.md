# 前端设计

> 本文档定义 AI Town Web 应用的设计语言、双视角导航（居民陪伴视角 / 导演运维台）、目录结构、状态管理与实时数据流。前端基于 React 19 + TanStack Router + Tailwind CSS v4 构建。

---

## 一、技术栈

| 类别       | 技术            | 版本  | 说明                                                        |
| ---------- | --------------- | ----- | ----------------------------------------------------------- |
| UI 渲染    | React           | 19.2  | 并发特性 + Actions                                          |
| 类型       | TypeScript      | 7.0   | 类型系统                                                    |
| 构建       | Vite (Rolldown) | 8.1   | Rust 内核构建与打包                                         |
| 编译器     | React Compiler  | 1.0   | 自动记忆化，免手写 useMemo/useCallback                      |
| 路由       | TanStack Router | 1.170 | 类型安全路由，文件路由                                      |
| 服务端状态 | TanStack Query  | 5.101 | 缓存、重试、增量失效与乐观更新                              |
| 客户端状态 | Zustand         | 5.0   | 轻量全局状态（登录态、Toast、陪伴/导演双视角）              |
| 组件库     | 自建 UI 库      | —     | Glassmorphism 基础组件（`src/components/ui/`）              |
| 样式       | Tailwind CSS    | v4    | 原子化 CSS，零运行时                                        |
| Lint       | oxlint          | 1.x   | Rust 内核静态检查                                           |
| 格式化     | oxfmt           | 0.58  | Rust 内核代码格式化                                         |
| 目标语法   | ES2024          | —     | 现代浏览器目标语法                                          |
| 图表       | Recharts        | 3.x   | 数据可视化                                                  |
| 动效       | Framer Motion   | 12.x  | 过渡与微动效                                                |
| 图标       | Lucide React    | 1.x   | 图标库                                                      |
| 测试       | Vitest + Testing Library | 4.x | 单元测试与 jsdom 组件测试                           |
| 包管理     | pnpm            | 11    | 包管理与脚本编排                                            |

### ES2024 特性示例

启用 ES2024 目标后，可使用最新 ECMAScript 特性：

```typescript
// Set 方法（ES2024）
const activeChars = new Set(["yuina", "koharu"]);
const cafeVisitors = new Set(["yuina", "rin"]);
const intersection = activeChars.intersection(cafeVisitors); // Set {'yuina'}

// Promise.withResolvers（ES2024）
const { promise, resolve, reject } = Promise.withResolvers<string>();
// 无需包装 new Promise((resolve, reject) => { ... })
```

`tsconfig.json` 配置：

```json
{
  "compilerOptions": {
    "target": "ES2024",
    "module": "ESNext",
    "moduleResolution": "bundler"
  }
}
```

### oxlint + oxfmt 配置

oxlint 使用 `oxlint.json`，oxfmt 使用 `.oxfmtrc.json`（搭配 `.oxfmtignore`）：

```json
// oxlint.json
{
  "categories": {
    "correctness": "error",
    "suspicious": "warn",
    "style": "warn",
    "perf": "warn"
  },
  "rules": {
    "correctness": {
      "noUnusedVariables": "error"
    },
    "style": {
      "noShoutyConstants": "warn"
    }
  }
}
```

运行命令：

```bash
oxlint src/            # lint
oxfmt src/             # 格式化（替代 prettier --write）
oxfmt --check src/     # 检查格式（CI 用）
```

### React Compiler 说明

启用 React Compiler 后，**无需手写 `useMemo`/`useCallback`/`React.memo`**，编译器自动分析并记忆化。代码更简洁，性能更优：

```typescript
// ❌ 旧写法（不再需要）
const value = useMemo(() => compute(a, b), [a, b]);
const handler = useCallback((e) => onClick(e), [onClick]);

// ✅ 新写法（React Compiler 自动优化）
const value = compute(a, b);
const handler = (e) => onClick(e);
```

`vite.config.ts` 启用：

```typescript
import { reactCompiler } from "babel-plugin-react-compiler";

export default defineConfig({
  plugins: [react({ babel: { plugins: [reactCompiler] } })],
});
```

---

## 二、设计语言：二次元现代风

### 2.1 设计关键词

**"轻盈、有呼吸感、带二次元温度"** —— 不堆砌粉嫩卡通元素，而是用现代设计语言承载二次元氛围。

### 2.2 视觉风格组合

| 风格元素                     | 说明                                                              |
| ---------------------------- | ----------------------------------------------------------------- |
| **玻璃拟态 (Glassmorphism)** | 半透明卡片 + 背景模糊 + 细边框，营造轻盈层次感                    |
| **柔和渐变**                 | 樱花粉→天蓝、暮光紫→粉，作为背景与大色块                          |
| **角色卡牌化**               | 角色以"卡牌"形式展示，hover 翻转/浮起，呼应抽卡/立绘文化          |
| **圆角与阴影**               | 大圆角（12–20px）+ 多层柔和阴影，避免尖锐感                       |
| **微动效**                   | Framer Motion 实现入场、悬停、状态切换的弹性动效                  |
| **二次元配色**               | 主色樱粉 `#FF8FAB`、辅色天蓝 `#7EC8E3`、点缀暮紫 `#B19CD9`        |
| **字体**                     | 中文用思源黑体/HarmonyOS Sans，英文用 Inter，标题可选衬线增加质感 |

### 2.3 配色系统（Tailwind v4 CSS 变量）

```css
/* styles/globals.css */
@import "tailwindcss";

@theme {
  /* 主色调 - 樱花粉 */
  --color-sakura-50: #fff5f8;
  --color-sakura-500: #ff8fab;
  --color-sakura-600: #f472a3;

  /* 辅色 - 天蓝 */
  --color-sky-soft-400: #7ec8e3;
  --color-sky-soft-500: #5bb5d8;

  /* 点缀 - 暮紫 */
  --color-twilight-400: #b19cd9;
  --color-twilight-500: #9b7ed6;

  /* 玻璃拟态 */
  --color-glass-bg: rgba(255, 255, 255, 0.55);
  --color-glass-border: rgba(255, 255, 255, 0.35);
  --color-glass-blur: 16px;

  /* 圆角 */
  --radius-card: 16px;
  --radius-pill: 9999px;

  /* 阴影 */
  --shadow-soft: 0 4px 20px rgba(255, 143, 171, 0.12);
  --shadow-hover: 0 8px 32px rgba(255, 143, 171, 0.2);
}
```

### 2.4 玻璃拟态卡片组件示例

```tsx
// components/ui/glass-card.tsx
import { motion } from "framer-motion";
import { cn } from "@/lib/utils";

export function GlassCard({ children, className, hover = true }: GlassCardProps) {
  return (
    <motion.div
      whileHover={hover ? { y: -4, scale: 1.01 } : undefined}
      transition={{ type: "spring", stiffness: 300, damping: 24 }}
      className={cn(
        "rounded-[--radius-card] border border-[--color-glass-border]",
        "bg-[--color-glass-bg] backdrop-blur-[--color-glass-blur]",
        "shadow-[--shadow-soft] hover:shadow-[--shadow-hover]",
        "transition-shadow",
        className,
      )}
    >
      {children}
    </motion.div>
  );
}
```

### 2.5 角色卡牌组件（二次元立绘风）

```tsx
// components/characters/character-card.tsx
import { motion } from "framer-motion";
import { GlassCard } from "@/components/ui/glass-card";

export function CharacterCard({ character }: { character: Character }) {
  return (
    <GlassCard className="overflow-hidden group">
      {/* 立绘区 - 渐变背景 + 头像 */}
      <div className="relative h-64 bg-gradient-to-br from-sakura-50 via-sky-soft-400/30 to-twilight-400/30">
        <img
          src={character.avatar_url}
          alt={character.name}
          className="absolute inset-0 w-full h-full object-cover object-top
                     transition-transform duration-500 group-hover:scale-105"
        />
        {/* 状态徽章 */}
        <span
          className="absolute top-3 right-3 px-3 py-1 rounded-full
                         bg-white/80 backdrop-blur text-xs font-medium"
        >
          {character.mood}
        </span>
      </div>

      {/* 信息区 */}
      <div className="p-5">
        <h3 className="text-lg font-semibold">{character.name}</h3>
        <p className="text-sm text-muted-foreground">{character.occupation}</p>
        <div className="mt-3 flex flex-wrap gap-1.5">
          {character.personality.map((tag) => (
            <span
              key={tag}
              className="px-2 py-0.5 text-xs rounded-full
                         bg-sakura-500/15 text-sakura-600"
            >
              {tag}
            </span>
          ))}
        </div>

        {/* 状态条 - 体力/饱腹 */}
        <div className="mt-4 space-y-2">
          <StatBar label="体力" value={character.stamina} color="bg-sky-soft-500" />
          <StatBar label="饱腹" value={character.satiety} color="bg-sakura-500" />
        </div>
      </div>
    </GlassCard>
  );
}
```

### 2.6 页面布局

```text
┌─────────────────────────────────────────────────────────────────────┐
│  顶部栏: Logo + 世界时钟 + 天气 + 全局搜索                          │
├──────────┬──────────────────────────────────────────────────────────┤
│          │                                                          │
│  侧边栏  │   主内容区 (玻璃拟态卡片网格)                            │
│  (毛玻璃)│                                                          │
│          │   ┌────────┐ ┌────────┐ ┌────────┐                      │
│  📊 仪表盘│   │ 角色卡 │ │ 角色卡 │ │ 角色卡 │                      │
│  🏘️ 小镇 │   └────────┘ └────────┘ └────────┘                      │
│  👥 角色 │                                                          │
│  🧩 模块 │   ┌────────────────────────────────────────┐            │
│  💬 会话 │   │  实时事件流 (左侧滚动列表)              │            │
│  📈 观测 │   └────────────────────────────────────────┘            │
│  ⚙️ 设置 │                                                          │
│          │                                                          │
└──────────┴──────────────────────────────────────────────────────────┘
```

侧边栏采用毛玻璃效果，悬浮于渐变背景之上。背景使用动态渐变（随虚拟时间变化：清晨粉橙→正午天蓝→黄昏紫粉→深夜靛蓝）。

---

## 三、页面路由与双视角导航

应用采用 **陪伴视角（`companion`） / 导演运维视角（`director`）** 双模式（`stores/viewMode.ts`），普通 `viewer` 默认只看到居民陪伴主链路；`admin` / `operator` 可切换导演视角访问运维控制台与调试面。实际路由已收敛为 **19 个业务路由**（单角色记忆、计划、反思、日记、关系、状态趋势统一整合至 `/characters/$characterId` 的 6 标签档案组件）：

| 路由 | 视角 / 权限 | 核心功能 |
| --- | --- | --- |
| `/login` | 公开 | 账号密码 / API Key 登录与零配置演示访客入口 |
| `/` | 陪伴 / 导演 | 首页：新手引导、最近续聊、今日小镇速报、初见推荐与实时状态栏 |
| `/map` | 陪伴 / 导演 | 2D SVG 小镇实时地图、昼夜天气换肤、6h/24h/72h 轨迹回放、广场公告与寄送礼物 |
| `/characters` | 陪伴 / 导演 | 居民列表与搜索筛选 |
| `/characters/$characterId` | 陪伴 / 导演 | 角色详情、6 标签成长档案（`CharacterArchiveTabs`，支持分页扩窗）与回忆纪念册导出 |
| `/chat/$characterId` | 陪伴 / 导演 | WebSocket Token 级流式对话（REST 自动降级）、本轮无痕模式、语音输入/TTS 朗读、回忆线索微标签与「TA 的记忆」侧栏 |
| `/notifications` | 陪伴 / 导演 | 通知中心、未读同步与主动分享防打扰/静音偏好（`SharePreferencesCard`） |
| `/world` | 导演 | 世界实时状态、时间重置与强制 World Tick |
| `/admin` | 导演（`admin`/`operator`） | 运维导航总台、系统状态概览与强制 Character Tick |
| `/monitoring` | 导演（`admin`/`operator`） | Prometheus 详细指标、社会涌现健康度（香农熵/基尼/分化度）、熔断/缓存统计与实时日志 |
| `/qq-monitor` | 导演（`admin`/`operator`） | OneBot QQ 通道入出站消息监控 |
| `/settings` | 导演（`admin`/`operator`） | 运行时配置在线热更新（`RuntimeConfigCard`）、模块状态与本地工具命名空间开关 |
| `/import` | 导演（`admin`） | 单条/批量 YAML 角色卡导入（失败明细展示与草稿保留） |
| `/export` | 导演（`admin`/`operator`） | 指定角色历史聊天记录导出（Markdown / JSON） |
| `/events` | 导演（`admin`/`operator`） | 世界事件差分时间线（支持 `event_type` 下推过滤） |
| `/actions` | 导演（`admin`/`operator`） | 全镇角色行为审计日志 |
| `/vector-search` | 导演（`admin`/`operator`） | pgvector 混合向量检索调试 |
| `/person-memory` | 导演（`admin`/`operator`） | 跨角色用户记忆列表与排查 |

### 3.1 工具命名空间开关 UI

设置页 `/settings` 中的本地工具命名空间卡片提供独立启停开关：

- **启用状态**：sakura 主题标签；禁用状态灰显；
- **交互**：点击开关调用 `PUT /api/v1/tools/servers/{name}/enabled`，后端持久化至 Redis `tools:enabled` 并经 Pub/Sub 广播失效所有副本缓存，前端由 TanStack Query 自动刷新列表。

详见 [API 设计文档](api-spec.md) 与 `packages/backend/src/api/tools.py`。

---

## 四、目录结构

```text
packages/frontend/
├── index.html
├── package.json
├── vite.config.ts                # TanStack Router + React Compiler 1.0 + Tailwind v4
├── tsconfig.json
└── src/
    ├── main.tsx                  # 应用入口（QueryClient + RouterProvider）
    ├── routeTree.gen.ts          # TanStack Router 生成路由树
    ├── index.css                 # Tailwind v4 主题变量与基础样式
    ├── routes/                   # 文件路由（19 个业务页面 + __root.tsx）
    │   ├── __root.tsx            # 根布局、登录守卫、ErrorBoundary 与 Dashboard Socket 挂载
    │   ├── login.tsx / index.tsx / map.tsx / world.tsx
    │   ├── characters.tsx / characters.index.tsx / characters.$characterId.tsx / chat.$characterId.tsx
    │   ├── notifications.tsx / admin.tsx / monitoring.tsx / qq-monitor.tsx / settings.tsx
    │   └── import.tsx / export.tsx / events.tsx / actions.tsx / vector-search.tsx / person-memory.tsx
    ├── components/
    │   ├── ui/                   # 基础组件（feedback / layout / primitives / index）
    │   ├── character/            # CharacterArchiveTabs 6 标签档案组件
    │   ├── chat/                 # ChatHeaderBar / ChatComposer / MemoryCuesChip / UserMemoryDrawer
    │   ├── map/                  # TownMapCanvas / TownMapInspector / TownInterventionPanel / TownReplayBar
    │   ├── monitoring/           # EmergencePanel / LogViewerCard / MonitoringCharts
    │   ├── notifications/        # SharePreferencesCard
    │   ├── settings/             # RuntimeConfigCard
    │   └── AnimeBackground.tsx / CharacterAvatar.tsx / ErrorBoundary.tsx / TownDigestCard.tsx / ...
    ├── hooks/
    │   ├── useChatSocket.ts      # 角色流式对话 WebSocket（Sec-WebSocket-Protocol 鉴权 + 重连）
    │   ├── useDashboardSocket.ts # 全局仪表盘实时订阅与前台可见页活跃心跳
    │   ├── useSpeechPlayer.ts    # TTS 语音播放与 ObjectURL 生命周期回收
    │   └── useVoiceInput.ts      # 浏览器 Web Speech API 语音听写
    ├── stores/
    │   ├── auth.ts               # 登录态、角色权限与退出清理
    │   ├── viewMode.ts           # 陪伴/导演双视角切换
    │   └── toast.ts              # 全局提示消息队列
    ├── lib/
    │   ├── api-client.ts         # 底层 fetch 封装、401 处理与 FastAPI 422 详情格式化
    │   ├── api.ts / api-admin.ts # 业务域与运维域 API 客户端
    │   ├── api-types.ts          # API 响应契约类型（引用 api-generated.d.ts）
    │   ├── queries.ts / queries-admin.ts / queries-keys.ts
    │   ├── companionStatus.ts    # 情绪/体力/饱腹度自然语言转译
    │   └── format.ts             # cleanCQCodes 与相对时间格式化
    └── types/
        └── api-generated.d.ts    # openapi-typescript 自动生成的后端契约类型
```

---

## 五、实时数据流与状态分层

### 5.1 状态分层

| 层 | 工具 | 职责 |
| --- | --- | --- |
| 服务端状态 | TanStack Query | 角色列表、消息历史、地图快照等可缓存数据；低频轮询仅作 WS 断连兜底 |
| 实时推送 | `useDashboardSocket` / `useChatSocket` | 接收 `/ws/dashboard` 与 `/ws/chat/{id}` 推送，直接写回或按前缀失效 Query 缓存 |
| 客户端状态 | Zustand | 登录态与 RBAC 角色（`auth.ts`）、陪伴/导演视角（`viewMode.ts`）、未读角标与 Toast |

### 5.2 Dashboard 实时订阅（`src/hooks/useDashboardSocket.ts`）

登录后于根布局挂载，经 `Sec-WebSocket-Protocol: ["bearer", token]` 子协议鉴权连接 `/ws/dashboard`（令牌不出现在 URL 或访问日志中）：

- 收到 `dashboard` 帧 → 直接更新 `queryKeys.world` 与 `queryKeys.health` 缓存中的 `world_tick`，避免反向触发 HTTP 轮询；
- 未读数变化 → 更新导航栏角标并失效 `queryKeys.notificationsAll`；
- Tick 或场景人数变化 → 失效 `queryKeys.townMap`、`queryKeys.scenes` 与 `queryKeys.townDigestAll`；
- 前台标签页可见时每 30 秒发送 `ping` 心跳，供后端跨进程刷新人类活跃戳（避免独立 Worker 误入 Eco 模式）；
- 收到 `1008` 鉴权拒绝立即停止重连并清理登录态；断线指数退避重连（上限 10 次），监听浏览器 `online` 事件即时恢复。

---

## 六、API 契约类型生成

```bash
# 1. 后端导出最新 OpenAPI Schema
cd packages/backend
uv run python scripts/export_openapi.py

# 2. 前端根据 openapi.json 生成 TypeScript 类型（输出至 src/types/api-generated.d.ts）
cd ../frontend
pnpm run gen:api
```

---

## 七、动态背景

背景渐变随虚拟世界时间变化，增强沉浸感：

```tsx
// components/layout/dynamic-background.tsx
const GRADIENTS = {
  dawn: "from-[#FFE5B4] via-[#FFCCE5] to-[#B19CD9]", // 清晨粉橙
  day: "from-[#A8D8FF] via-[#C7CEEA] to-[#E0C3FC]", // 正午天蓝
  dusk: "from-[#FFB088] via-[#FF8FAB] to-[#B19CD9]", // 黄昏紫粉
  night: "from-[#2C3E50] via-[#4A4063] to-[#6C5B7B]", // 深夜靛蓝
};

export function DynamicBackground({ worldTime }: { worldTime: Date }) {
  const phase = getDayPhase(worldTime); // dawn | day | dusk | night
  return (
    <div
      className={`fixed inset-0 -z-10 bg-gradient-to-br ${GRADIENTS[phase]}
                     transition-all duration-[3000ms]`}
    />
  );
}
```

---

## 八、构建与部署

### 8.1 开发

```bash
cd packages/frontend
pnpm install
pnpm gen:api                # 生成 OpenAPI 类型
pnpm dev                    # Vite 开发服务器
```

### 8.2 Lint 与格式化

```bash
pnpm lint                   # oxlint + oxfmt --check
pnpm format                 # oxfmt src/
pnpm typecheck              # tsc --noEmit
```

`oxlint.json` 示例（oxlint + oxfmt 共用）：

```json
{
  "$schema": "https://raw.githubusercontent.com/oxlint/oxlint/main/schema.json",
  "categories": {
    "correctness": "error",
    "suspicious": "warn",
    "style": "warn",
    "perf": "warn"
  },
  "rules": {
    "correctness": {
      "noUnusedVariables": "error"
    },
    "react": {
      "exhaustiveDeps": "off"
    },
    "reactHooks": {
      "rulesOfHooks": "error"
    }
  },
  "ignorePatterns": ["dist", "node_modules", "src/api/types.ts"]
}
```

> React Compiler 启用后，`exhaustiveDeps` 可关闭——编译器已保证依赖正确性。oxfmt 会自动遵循 oxlint.json 的配置。

### 8.3 构建

```bash
pnpm build                  # 输出到 dist/
pnpm preview                # 预览生产构建
```

### 8.4 测试

| 类型     | 工具                          |
| -------- | ----------------------------- |
| 单元测试 | Vitest                        |
| 组件测试 | Testing Library + jsdom       |

---

## 九、相关文档

| 主题             | 文档                                 |
| ---------------- | ------------------------------------ |
| API 端点         | [api-spec.md](api-spec.md)           |
| 可观测性前端展示 | [observability.md](observability.md) |
| 部署与运维       | [deployment.md](deployment.md)       |
