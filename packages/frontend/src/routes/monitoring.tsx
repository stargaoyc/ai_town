import { createFileRoute } from "@tanstack/react-router";
import { useState, useMemo } from "react";
import { motion } from "framer-motion";
import {
  Activity,
  Database,
  Clock,
  Server,
  Zap,
  AlertTriangle,
  CheckCircle,
  XCircle,
} from "lucide-react";
import {
  GlassCard,
  PageHeader,
  StatCard,
  LoadingSpinner,
  ErrorDisplay,
  StatusBadge,
} from "@/components/ui";
import { EmergencePanel, ObservabilityHubNav } from "@/components/monitoring/EmergencePanel";
import { LogViewerCard } from "@/components/monitoring/LogViewerCard";
import { MonitoringCharts } from "@/components/monitoring/MonitoringCharts";
import { useCharacters, useDetailedMetrics, useLogs } from "@/lib/queries";

export const Route = createFileRoute("/monitoring")({
  component: MonitoringPage,
});

// 格式化数字
function formatNum(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(2)}K`;
  return n.toLocaleString();
}

const container = {
  hidden: { opacity: 0 },
  show: { opacity: 1, transition: { staggerChildren: 0.05 } },
};

const item = {
  hidden: { opacity: 0, y: 20 },
  show: { opacity: 1, y: 0 },
};

function MonitoringPage() {
  const [logLevel, setLogLevel] = useState<string | undefined>(undefined);
  const [logLines, setLogLines] = useState(100);

  const {
    data: metricsData,
    isLoading: metricsLoading,
    error: metricsError,
  } = useDetailedMetrics();
  const { data: logsData, isLoading: logsLoading, error: logsError } = useLogs(logLines, logLevel);
  const { data: charactersData } = useCharacters();

  const characterNameMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const c of charactersData?.data ?? []) {
      map.set(c.id, c.name);
    }
    return map;
  }, [charactersData?.data]);

  const metrics = metricsData?.data;
  const logs = logsData?.data ?? [];

  // Action 执行统计图表数据
  const actionChartData = useMemo(() => {
    if (!metrics?.actions?.by_action) return [];
    return Object.entries(metrics.actions.by_action)
      .map(([actionId, counts]) => ({
        name: actionId,
        成功: counts.success,
        失败: counts.failed,
      }))
      .sort((a, b) => b.成功 + b.失败 - (a.成功 + a.失败))
      .slice(0, 10);
  }, [metrics]);

  // LLM Token 饼图数据
  const tokenPieData = useMemo(() => {
    if (!metrics?.llm?.tokens) return [];
    return Object.entries(metrics.llm.tokens).map(([model, tokens]) => ({
      name: model,
      value: tokens.prompt + tokens.completion,
    }));
  }, [metrics]);

  // 角色 Tick Top 5（优先展示居民姓名，未命中回退 UUID 前 8 位）
  const charTickData = useMemo(() => {
    if (!metrics?.characters?.by_character) return [];
    return Object.entries(metrics.characters.by_character)
      .map(([charId, count]) => ({
        name: characterNameMap.get(charId) ?? charId.slice(0, 8),
        ticks: count,
      }))
      .sort((a, b) => b.ticks - a.ticks)
      .slice(0, 5);
  }, [metrics, characterNameMap]);

  // HTTP 请求 Top 5
  const httpReqData = useMemo(() => {
    if (!metrics?.http?.requests) return [];
    return Object.entries(metrics.http.requests)
      .map(([path, info]) => ({ name: path, 请求数: info.total }))
      .sort((a, b) => b.请求数 - a.请求数)
      .slice(0, 5);
  }, [metrics]);

  return (
    <div className="space-y-6 animate-fade-in-up">
      <PageHeader
        title="系统监控"
        subtitle="集成 Prometheus 指标、社会仿真健康度与系统日志"
        icon="📡"
        backTo="/admin"
        backLabel="返回管理"
      />

      <ObservabilityHubNav active="/monitoring" />

      {/* 状态总览条 */}
      <GlassCard hover={false}>
        <div className="flex items-center justify-between flex-wrap gap-3">
          <div className="flex items-center gap-2 text-twilight-500">
            <Activity className="w-5 h-5 text-sakura-500" />
            <span className="font-semibold">实时监控总览</span>
          </div>
          <div className="flex items-center gap-3">
            <span className="text-xs text-twilight-400 flex items-center gap-1">
              <Clock className="w-3.5 h-3.5" />
              自动刷新中
            </span>
            <StatusBadge
              status={metricsLoading ? "warning" : "ok"}
              label={metricsLoading ? "加载中" : "实时"}
            />
          </div>
        </div>
      </GlassCard>

      {metricsLoading && !metrics && <LoadingSpinner text="正在拉取监控指标..." />}
      {metricsError && !metrics && <ErrorDisplay error={metricsError as Error} />}

      {metrics && (
        <motion.div variants={container} initial="hidden" animate="show" className="space-y-6">
          {/* 系统状态大卡片 */}
          <motion.div variants={item}>
            <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-4">
              <StatCard
                title="World Tick"
                value={formatNum(metrics.world?.tick_total ?? 0)}
                icon="🌍"
                color="sakura"
              />
              <StatCard
                title="当前 Tick ID"
                value={`#${metrics.world?.current_tick_id ?? 0}`}
                icon="⏱️"
                color="sky"
              />
              <StatCard
                title="角色 Tick"
                value={formatNum(metrics.characters?.tick_total ?? 0)}
                icon="👥"
                color="twilight"
              />
              <StatCard
                title="活跃角色"
                value={metrics.system?.active_characters ?? 0}
                icon="✨"
                color="sakura"
              />
              <StatCard
                title="LLM 调用"
                value={formatNum(metrics.llm?.calls_total ?? 0)}
                icon="🤖"
                color="sky"
              />
              <StatCard
                title="LLM 成本"
                value={`$${(metrics.llm?.cost_total_usd ?? 0).toFixed(4)}`}
                icon="💰"
                color="twilight"
              />
            </div>
          </motion.div>

          {/* 社会仿真健康度（Emergence Telemetry） */}
          <motion.div variants={item}>
            <EmergencePanel emergence={metrics.emergence} />
          </motion.div>

          {/* Redis & 错误状态 */}
          <motion.div variants={item}>
            <div className="grid md:grid-cols-4 gap-4">
              <div className="p-5 rounded-2xl bg-gradient-to-br from-white/40 to-sky-soft-100/40 border border-white/50 backdrop-blur-sm shadow-soft">
                <div className="flex items-center justify-between mb-2">
                  <div className="text-sm text-twilight-400 font-medium flex items-center gap-1">
                    <Database className="w-4 h-4" />
                    Redis
                  </div>
                </div>
                <StatusBadge
                  status={metrics.system?.redis_connected === 1 ? "ok" : "error"}
                  label={metrics.system?.redis_connected === 1 ? "已连接" : "已断开"}
                />
              </div>
              <div className="p-5 rounded-2xl bg-gradient-to-br from-white/40 to-sakura-100/40 border border-white/50 backdrop-blur-sm shadow-soft">
                <div className="text-sm text-twilight-400 font-medium flex items-center gap-1 mb-2">
                  <AlertTriangle className="w-4 h-4" />
                  World 错误
                </div>
                <div
                  className={`text-xl font-bold ${metrics.world?.errors_total ? "text-red-500" : "text-emerald-500"}`}
                >
                  {metrics.world?.errors_total ?? 0}
                </div>
              </div>
              <div className="p-5 rounded-2xl bg-gradient-to-br from-white/40 to-twilight-100/40 border border-white/50 backdrop-blur-sm shadow-soft">
                <div className="text-sm text-twilight-400 font-medium flex items-center gap-1 mb-2">
                  <Zap className="w-4 h-4" />
                  LLM Token 总量
                </div>
                <div className="text-xl font-bold text-twilight-500">
                  {formatNum(metrics.llm?.tokens_total ?? 0)}
                </div>
              </div>
              <div className="p-5 rounded-2xl bg-gradient-to-br from-white/40 to-sakura-100/40 border border-white/50 backdrop-blur-sm shadow-soft">
                <div className="text-sm text-twilight-400 font-medium flex items-center gap-1 mb-2">
                  <Server className="w-4 h-4" />
                  Tick 平均耗时
                </div>
                <div className="text-xl font-bold text-sakura-500">
                  {metrics.world?.duration_count
                    ? `${((metrics.world?.duration_sum ?? 0) / metrics.world!.duration_count!).toFixed(3)}s`
                    : "—"}
                </div>
              </div>
            </div>
          </motion.div>

          {/* 双系统决策分流 / Prompt Cache / 按能力隔离熔断器 */}
          {(metrics.characters?.decision_paths ||
            metrics.llm?.prompt_cache ||
            metrics.llm?.circuit_breakers) && (
            <motion.div variants={item}>
              <div className="grid md:grid-cols-3 gap-4">
                {metrics.characters?.decision_paths && (
                  <GlassCard hover={false} className="space-y-2">
                    <div className="text-sm font-semibold text-sakura-600">双系统决策分流</div>
                    <div className="flex flex-wrap gap-2 text-xs">
                      {Object.entries(metrics.characters.decision_paths).map(([path, count]) => (
                        <span
                          key={path}
                          className="px-2.5 py-1 rounded-xl bg-white/60 border border-white/60 text-twilight-600 font-mono"
                        >
                          {path}: <strong>{count}</strong>
                        </span>
                      ))}
                    </div>
                  </GlassCard>
                )}
                {metrics.llm?.prompt_cache && (
                  <GlassCard hover={false} className="space-y-2">
                    <div className="text-sm font-semibold text-sky-soft-600">
                      Prompt Prefix Cache
                    </div>
                    {(() => {
                      const cached = metrics.llm.prompt_cache?.cached ?? 0;
                      const uncached = metrics.llm.prompt_cache?.uncached ?? 0;
                      const total = cached + uncached;
                      const rate = total > 0 ? ((cached / total) * 100).toFixed(1) : "0.0";
                      return (
                        <div className="text-xs text-twilight-500 space-y-1">
                          <div className="text-xl font-bold text-sky-soft-600">{rate}%</div>
                          <div>
                            命中 {formatNum(cached)} / 未命中 {formatNum(uncached)} tokens
                          </div>
                        </div>
                      );
                    })()}
                  </GlassCard>
                )}
                {metrics.llm?.circuit_breakers && (
                  <GlassCard hover={false} className="space-y-2">
                    <div className="text-sm font-semibold text-twilight-600">分能力熔断状态</div>
                    <div className="flex flex-wrap gap-2">
                      {Object.entries(metrics.llm.circuit_breakers).map(([cap, stateVal]) => (
                        <StatusBadge
                          key={cap}
                          status={stateVal === 0 ? "ok" : stateVal === 1 ? "warning" : "error"}
                          label={`${cap}: ${stateVal === 0 ? "CLOSED" : stateVal === 1 ? "HALF_OPEN" : "OPEN"}`}
                        />
                      ))}
                    </div>
                  </GlassCard>
                )}
              </div>
            </motion.div>
          )}

          {/* 行为 / Token / 角色 Tick / HTTP 图表区（独立子组件） */}
          <MonitoringCharts
            actionChartData={actionChartData}
            tokenPieData={tokenPieData}
            charTickData={charTickData}
            httpReqData={httpReqData}
          />

          {/* 消息处理统计 */}
          {metrics.messages?.by_platform &&
            Object.keys(metrics.messages.by_platform).length > 0 && (
              <motion.div variants={item}>
                <GlassCard hover={false}>
                  <h3 className="font-semibold text-sakura-600 mb-4 flex items-center gap-2 text-lg">
                    <CheckCircle className="w-5 h-5" />
                    消息处理统计（按平台）
                  </h3>
                  <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                    {Object.entries(metrics.messages.by_platform).map(([platform, counts]) => (
                      <div
                        key={platform}
                        className="p-4 rounded-xl bg-white/40 border border-white/50"
                      >
                        <div className="text-sm text-twilight-400 font-medium mb-2">{platform}</div>
                        <div className="flex items-center gap-3">
                          <span className="flex items-center gap-1 text-emerald-600 text-sm font-semibold">
                            <CheckCircle className="w-3.5 h-3.5" />
                            {counts.success}
                          </span>
                          <span className="flex items-center gap-1 text-red-500 text-sm font-semibold">
                            <XCircle className="w-3.5 h-3.5" />
                            {counts.failed}
                          </span>
                        </div>
                      </div>
                    ))}
                  </div>
                </GlassCard>
              </motion.div>
            )}
        </motion.div>
      )}

      {/* 系统日志面板（独立子组件） */}
      <LogViewerCard
        logs={logs}
        source={logsData?.source}
        isLoading={logsLoading}
        error={logsError}
        logLevel={logLevel}
        logLines={logLines}
        onChangeLevel={setLogLevel}
        onChangeLines={setLogLines}
      />
    </div>
  );
}
