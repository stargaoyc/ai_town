import { createFileRoute } from "@tanstack/react-router";
import { motion } from "framer-motion";
import { Globe, Target } from "lucide-react";
import {
  GlassCard,
  ErrorDisplay,
  StatCard,
  PageHeader,
  SkeletonList,
  EmptyState,
} from "@/components/ui";
import { DEFAULT_WEATHER_META, WEATHER_LABELS } from "@/components/map/mapConstants";
import { useWorld, useActions } from "@/lib/queries";

export const Route = createFileRoute("/world")({
  component: WorldPage,
});

const container = {
  hidden: { opacity: 0 },
  show: { opacity: 1, transition: { staggerChildren: 0.08 } },
};

const item = {
  hidden: { opacity: 0, y: 16 },
  show: { opacity: 1, y: 0 },
};

function WorldPage() {
  const { data: world, isLoading, error } = useWorld();
  const { data: actionsData, isLoading: actionsLoading, error: actionsError } = useActions();

  return (
    <div className="space-y-6 animate-fade-in-up">
      <PageHeader title="世界状态" subtitle="虚拟时间、天气与可用行为" icon="🌍" />

      {isLoading && <SkeletonList count={1} />}
      {error && <ErrorDisplay error={error} />}

      {world && (
        <motion.div variants={container} initial="hidden" animate="show">
          <motion.div variants={item}>
            <GlassCard>
              <h3 className="font-semibold text-sakura-600 mb-4 flex items-center gap-2 text-lg">
                <Globe className="w-5 h-5" /> 当前状态
              </h3>
              <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
                <StatCard
                  title="虚拟时间"
                  value={world.world_time ? world.world_time.replace("T", " ").slice(0, 16) : "—"}
                  icon="🕐"
                />
                <StatCard
                  title="天气"
                  value={(() => {
                    const meta = WEATHER_LABELS[world.weather] ?? DEFAULT_WEATHER_META;
                    return `${meta.emoji} ${meta.label}`;
                  })()}
                  icon="🌤️"
                  color="twilight"
                />
                <StatCard
                  title="气温"
                  value={world.temperature != null ? `${world.temperature}°C` : "—"}
                  icon="🌡️"
                  color="sakura"
                />
                <StatCard title="World Tick" value={`#${world.tick_id}`} icon="⏱️" color="sky" />
                <StatCard title="活跃角色" value={world.active_characters} icon="👥" />
              </div>
            </GlassCard>
          </motion.div>
        </motion.div>
      )}

      <motion.div variants={container} initial="hidden" animate="show">
        <motion.div variants={item}>
          <GlassCard>
            <h3 className="font-semibold text-sakura-600 mb-4 flex items-center gap-2 text-lg">
              <Target className="w-5 h-5" /> 可用 Action
            </h3>
            {actionsLoading && <SkeletonList count={1} />}
            {actionsError && <ErrorDisplay error={actionsError} />}
            {!actionsLoading && !actionsError && actionsData?.data?.length === 0 && (
              <EmptyState icon="🎯" title="暂无 Action" />
            )}
            {actionsData && actionsData.data.length > 0 && (
              <div className="grid md:grid-cols-2 gap-3">
                {actionsData.data.map((action) => (
                  <motion.div
                    key={action.id}
                    whileHover={{ scale: 1.02, y: -2 }}
                    className="p-4 rounded-2xl bg-white/30 border border-white/20 hover:bg-white/50 hover:shadow-soft transition-all cursor-default"
                  >
                    <div className="flex items-center justify-between mb-1">
                      <span className="font-semibold text-sakura-600">{action.name}</span>
                      <span className="px-2.5 py-0.5 rounded-full text-xs bg-twilight-100 text-twilight-500 font-medium">
                        {action.category}
                      </span>
                    </div>
                    {action.description && (
                      <p className="text-sm text-twilight-400 mt-1">{action.description}</p>
                    )}
                  </motion.div>
                ))}
              </div>
            )}
          </GlassCard>
        </motion.div>
      </motion.div>
    </div>
  );
}
