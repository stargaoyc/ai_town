import { createFileRoute } from "@tanstack/react-router";
import { motion } from "framer-motion";
import { Link } from "@tanstack/react-router";
import { Settings, Zap, CheckCircle2, XCircle, LayoutGrid } from "lucide-react";
import {
  GlassCard,
  ErrorDisplay,
  StatusBadge,
  StatCard,
  PageHeader,
  SkeletonList,
  AnimeButton,
} from "@/components/ui";
import { useAdminStatus, useForceTick } from "@/lib/queries";

export const Route = createFileRoute("/admin")({
  component: AdminPage,
});

const container = {
  hidden: { opacity: 0 },
  show: { opacity: 1, transition: { staggerChildren: 0.08 } },
};

const item = {
  hidden: { opacity: 0, y: 16 },
  show: { opacity: 1, y: 0 },
};

// 收敛后的分组功能导航（消除 21 个平铺调试入口的视觉碎片化；单角色档案已整合进角色详情页内部 Tab）
const navGroups = [
  {
    title: "可观测中心（统一多标签工作台）",
    links: [
      {
        to: "/monitoring" as const,
        label: "系统监控 & 涌现健康",
        icon: "📡",
        desc: "指标、涌现熵/基尼与实时日志",
      },
      {
        to: "/metrics" as const,
        label: "Prometheus 指标",
        icon: "📈",
        desc: "原始 Prometheus 指标面板",
      },
      {
        to: "/cost" as const,
        label: "LLM 成本仪表",
        icon: "💰",
        desc: "按角色/日期的 Token 与账单",
      },
      {
        to: "/qq-monitor" as const,
        label: "QQ 通道监控",
        icon: "💬",
        desc: "OneBot 入出站消息流",
      },
      {
        to: "/snapshots" as const,
        label: "世界快照",
        icon: "📸",
        desc: "冷启动检查点与状态快照",
      },
    ],
  },
  {
    title: "世界事件、角色卡与会话资产",
    links: [
      {
        to: "/import" as const,
        label: "角色卡导入",
        icon: "📥",
        desc: "导入或批量更新 YAML 角色卡",
      },
      {
        to: "/character-card" as const,
        label: "角色卡预览",
        icon: "🎴",
        desc: "检验角色卡字段与配置",
      },
      {
        to: "/export" as const,
        label: "聊天记录导出",
        icon: "📦",
        desc: "导出指定角色的历史对话",
      },
      {
        to: "/events" as const,
        label: "世界事件流",
        icon: "⏱️",
        desc: "时间/天气/场景/节日差分流",
      },
      {
        to: "/actions" as const,
        label: "行为审计日志",
        icon: "📝",
        desc: "全镇角色行为执行记录",
      },
      {
        to: "/shares" as const,
        label: "主动分享记录",
        icon: "📤",
        desc: "角色主动推送与履约回信历史",
      },
      {
        to: "/conversations" as const,
        label: "会话总览",
        icon: "🗨️",
        desc: "跨角色会话管理",
      },
    ],
  },
  {
    title: "全局调试与深度检验（单角色维度已整合至角色详情页 Tab）",
    links: [
      {
        to: "/vector-search" as const,
        label: "向量检索调试",
        icon: "🔍",
        desc: "pgvector 混合检索与相似度测试",
      },
      {
        to: "/person-memory" as const,
        label: "用户记忆管理",
        icon: "👤",
        desc: "查看与排查角色对用户的记忆",
      },
      {
        to: "/relationships" as const,
        label: "全局关系图谱",
        icon: "🔗",
        desc: "全镇角色社交网络",
      },
      {
        to: "/compare" as const,
        label: "多角色对比",
        icon: "🔄",
        desc: "横向对比多位居民状态",
      },
      {
        to: "/memories" as const,
        label: "记忆时间线",
        icon: "🧠",
        desc: "按角色查看情景记忆流",
      },
      {
        to: "/diaries" as const,
        label: "角色日记",
        icon: "📖",
        desc: "日/周/月/年叙事归档",
      },
      {
        to: "/reflections" as const,
        label: "反思洞察",
        icon: "💭",
        desc: "批次反思与跨期元反思",
      },
      {
        to: "/plans" as const,
        label: "规划系统",
        icon: "📋",
        desc: "角色长期/短期/当日计划",
      },
      {
        to: "/state-charts" as const,
        label: "状态趋势图",
        icon: "📊",
        desc: "生理与情绪历史曲线",
      },
    ],
  },
];

function AdminPage() {
  const { data: status, isLoading, error } = useAdminStatus();
  const forceTick = useForceTick();

  return (
    <div className="space-y-6 animate-fade-in-up">
      <PageHeader
        title="导演与系统控制台"
        subtitle="运维操作、可观测工作台与世界治理入口"
        icon="⚙️"
      />

      {/* 分组收敛功能导航区 */}
      <motion.div variants={container} initial="hidden" animate="show" className="space-y-4">
        {navGroups.map((group) => (
          <GlassCard key={group.title} hover={false}>
            <h3 className="font-semibold text-sakura-600 mb-3 flex items-center gap-2 text-base">
              <LayoutGrid className="w-4 h-4" />
              {group.title}
            </h3>
            <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-3">
              {group.links.map((tl) => (
                <motion.div key={tl.to} variants={item}>
                  <Link
                    to={tl.to}
                    className="block p-3.5 rounded-2xl bg-white/45 border border-white/45 hover:border-sakura-200/60 hover:bg-sakura-50/40 transition-all hover:scale-[1.01] group"
                  >
                    <div className="flex items-start gap-2.5">
                      <span className="text-xl shrink-0">{tl.icon}</span>
                      <div className="min-w-0">
                        <div className="font-medium text-twilight-600 text-sm group-hover:text-sakura-600 transition-colors">
                          {tl.label}
                        </div>
                        <div className="text-xs text-twilight-400 mt-0.5 truncate">{tl.desc}</div>
                      </div>
                    </div>
                  </Link>
                </motion.div>
              ))}
            </div>
          </GlassCard>
        ))}
      </motion.div>

      {isLoading && <SkeletonList count={2} />}
      {error && <ErrorDisplay error={error} />}

      {status && (
        <motion.div variants={container} initial="hidden" animate="show" className="space-y-6">
          <motion.div variants={item}>
            <GlassCard>
              <h3 className="font-semibold text-sakura-600 mb-4 flex items-center gap-2 text-lg">
                <Settings className="w-5 h-5" /> 系统状态
              </h3>
              <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
                <div className="p-4 rounded-2xl bg-gradient-to-br from-white/40 to-sakura-50/30 border border-white/20">
                  <div className="text-sm text-twilight-400 mb-2">World Engine</div>
                  <StatusBadge
                    status={status.world_engine.running ? "ok" : "error"}
                    label={status.world_engine.running ? "运行中" : "停止"}
                  />
                </div>
                <div className="p-4 rounded-2xl bg-gradient-to-br from-white/40 to-sky-soft-50/30 border border-white/20">
                  <div className="text-sm text-twilight-400 mb-2">Character Engine</div>
                  <StatusBadge
                    status={status.character_engine.available ? "ok" : "idle"}
                    label={status.character_engine.available ? "可用" : "未启动"}
                  />
                </div>
                <div className="p-4 rounded-2xl bg-gradient-to-br from-white/40 to-twilight-50/30 border border-white/20">
                  <div className="text-sm text-twilight-400 mb-2">Redis</div>
                  <StatusBadge
                    status={status.redis === "connected" ? "ok" : "error"}
                    label={status.redis === "connected" ? "已连接" : "断开"}
                  />
                </div>
                <StatCard title="Tick ID" value={`#${status.world_engine.tick_id}`} icon="⏱️" />
              </div>
            </GlassCard>
          </motion.div>

          <motion.div variants={item}>
            <GlassCard>
              <h3 className="font-semibold text-sakura-600 mb-4 flex items-center gap-2 text-lg">
                <Zap className="w-5 h-5" /> 运维操作
              </h3>
              <div className="flex items-center gap-4 flex-wrap">
                <AnimeButton onClick={() => forceTick.mutate()} disabled={forceTick.isPending}>
                  {forceTick.isPending ? "⏳ 执行中..." : "⚡ 强制 Tick"}
                </AnimeButton>
                {forceTick.isSuccess && (
                  <motion.span
                    initial={{ opacity: 0, scale: 0.9 }}
                    animate={{ opacity: 1, scale: 1 }}
                    className="flex items-center gap-1.5 text-sm text-emerald-600 px-3 py-1.5 rounded-xl bg-emerald-50/80 border border-emerald-200/50"
                  >
                    <CheckCircle2 className="w-4 h-4" />
                    Tick 已触发
                  </motion.span>
                )}
                {forceTick.isError && (
                  <motion.span
                    initial={{ opacity: 0, scale: 0.9 }}
                    animate={{ opacity: 1, scale: 1 }}
                    className="flex items-center gap-1.5 text-sm text-red-600 px-3 py-1.5 rounded-xl bg-red-50/80 border border-red-200/50"
                  >
                    <XCircle className="w-4 h-4" />
                    失败: {forceTick.error.message}
                  </motion.span>
                )}
              </div>
            </GlassCard>
          </motion.div>
        </motion.div>
      )}
    </div>
  );
}
