import { Link } from "@tanstack/react-router";
import { Compass, HeartHandshake, Network, Sparkles } from "lucide-react";
import { GlassCard, StatusBadge } from "@/components/ui";
import type { DetailedMetrics } from "@/lib/api-types";

const OBSERVABILITY_TABS = [
  { to: "/monitoring" as const, label: "总览与日志" },
  { to: "/metrics" as const, label: "Prometheus 指标" },
  { to: "/cost" as const, label: "LLM 成本" },
  { to: "/snapshots" as const, label: "世界快照" },
  { to: "/qq-monitor" as const, label: "QQ 通道" },
];

export function ObservabilityHubNav({ active }: { active: string }) {
  return (
    <div className="flex flex-wrap items-center gap-1.5 p-1.5 rounded-2xl bg-white/55 border border-white/60 w-fit">
      {OBSERVABILITY_TABS.map((t) => (
        <Link
          key={t.to}
          to={t.to}
          className={`px-3 py-1.5 rounded-xl text-xs font-medium transition-all ${
            active === t.to
              ? "bg-sakura-100 text-sakura-700 shadow-sm"
              : "text-twilight-500 hover:bg-white/70 hover:text-sakura-600"
          }`}
        >
          {t.label}
        </Link>
      ))}
    </div>
  );
}

export function EmergencePanel({ emergence }: { emergence?: DetailedMetrics["emergence"] }) {
  if (!emergence) return null;
  const normEntropy = emergence.action_normalized_entropy ?? 0;
  const gini = emergence.scene_crowd_gini ?? 0;
  const bestRatio = emergence.relation_best_friend_ratio ?? 0;
  const fulfillRate = emergence.commitment_fulfillment_rate ?? 1;

  const entropyOk = normEntropy >= 0.5 || (emergence.action_shannon_entropy ?? 0) === 0;
  const giniOk = gini <= 0.7;
  const relationOk = bestRatio <= 0.6;

  return (
    <GlassCard hover={false} className="space-y-4">
      <div className="flex items-center justify-between flex-wrap gap-2">
        <h3 className="font-semibold text-sakura-600 flex items-center gap-2 text-lg">
          <Sparkles className="w-5 h-5" />
          社会仿真健康度（Emergence Telemetry）
        </h3>
        <StatusBadge
          status={entropyOk && giniOk && relationOk ? "ok" : "warning"}
          label={entropyOk && giniOk && relationOk ? "涌现健康" : "需关注同质化"}
        />
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
        <div className="p-3.5 rounded-2xl bg-white/55 border border-white/50 space-y-1">
          <div className="text-xs text-twilight-400 flex items-center gap-1.5">
            <Compass className="w-3.5 h-3.5 text-sakura-500" />
            动作归一化香农熵
          </div>
          <div className="text-xl font-bold text-twilight-700">{normEntropy.toFixed(3)}</div>
          <div className="text-[11px] text-twilight-400">
            H={(emergence.action_shannon_entropy ?? 0).toFixed(2)} · 主导：
            {emergence.dominant_action ?? "—"}
          </div>
        </div>

        <div className="p-3.5 rounded-2xl bg-white/55 border border-white/50 space-y-1">
          <div className="text-xs text-twilight-400 flex items-center gap-1.5">
            <Network className="w-3.5 h-3.5 text-sky-soft-500" />
            场景人群基尼系数
          </div>
          <div className="text-xl font-bold text-twilight-700">{gini.toFixed(3)}</div>
          <div className="text-[11px] text-twilight-400">
            {giniOk ? "居民分布均衡（≤0.70）" : "存在扎堆拥挤倾向"}
          </div>
        </div>

        <div className="p-3.5 rounded-2xl bg-white/55 border border-white/50 space-y-1">
          <div className="text-xs text-twilight-400 flex items-center gap-1.5">
            <HeartHandshake className="w-3.5 h-3.5 text-rose-500" />
            关系分化度 / 熵
          </div>
          <div className="text-xl font-bold text-twilight-700">
            {(emergence.relation_tier_entropy ?? 0).toFixed(2)}
          </div>
          <div className="text-[11px] text-twilight-400">
            均强 {emergence.relation_mean_strength ?? 0} (±{emergence.relation_std_strength ?? 0}) ·
            挚友比 {Math.round(bestRatio * 100)}%
          </div>
        </div>

        <div className="p-3.5 rounded-2xl bg-white/55 border border-white/50 space-y-1">
          <div className="text-xs text-twilight-400 flex items-center gap-1.5">
            <Sparkles className="w-3.5 h-3.5 text-amber-500" />
            承诺履约闭环率
          </div>
          <div className="text-xl font-bold text-twilight-700">
            {Math.round(fulfillRate * 100)}%
          </div>
          <div className="text-[11px] text-twilight-400">
            已履约 {emergence.commitments_completed ?? 0} / 总约定{" "}
            {emergence.commitments_total ?? 0}
          </div>
        </div>
      </div>
    </GlassCard>
  );
}
