import { useMemo } from "react";
import { createFileRoute, Link } from "@tanstack/react-router";
import { motion } from "framer-motion";
import { Activity, Clock, Map as MapIcon, MessageCircle, Sparkles, Users } from "lucide-react";
import { GlassCard, ErrorDisplay, StatusBadge, PageHeader, SkeletonList } from "@/components/ui";
import { CharacterAvatar } from "@/components/CharacterAvatar";
import { RecommendedCharactersCard } from "@/components/RecommendedCharactersCard";
import { TownDigestCard } from "@/components/TownDigestCard";
import { TownOnboardingTour } from "@/components/TownOnboardingTour";
import { DEFAULT_WEATHER_META, MOOD_EMOJI, WEATHER_LABELS } from "@/components/map/mapConstants";
import { formatRelativeTime } from "@/lib/format";
import { useHealth, useWorld, useCharacters, useConversations } from "@/lib/queries";
import { useAuthStore } from "@/stores/auth";
import { useEffectiveViewMode } from "@/stores/viewMode";

export const Route = createFileRoute("/")({
  component: HomePage,
});

const container = {
  hidden: { opacity: 0 },
  show: {
    opacity: 1,
    transition: { staggerChildren: 0.08 },
  },
};

const item = {
  hidden: { opacity: 0, y: 16 },
  show: { opacity: 1, y: 0 },
};

function HomePage() {
  const canAccessDirector = useAuthStore((s) => s.canAccessDirector);
  const isDirectorView = useEffectiveViewMode() === "director";
  const health = useHealth();
  const world = useWorld();
  const characters = useCharacters({ active_only: true });
  const conversations = useConversations(20);
  const activeList = characters.data?.data ?? [];
  const weatherMeta = WEATHER_LABELS[world.data?.weather ?? "sunny"] ?? DEFAULT_WEATHER_META;

  // 老用户优先展示最近聊过的居民，首屏一点击即可续聊；未结识新用户则继续优先看初见推荐
  const recentFriends = useMemo(() => {
    const convs = conversations.data?.data ?? [];
    if (convs.length === 0 || activeList.length === 0) return [];
    const byId = new Map(activeList.map((c) => [c.id, c]));
    const seen = new Set<string>();
    const result: Array<{ char: (typeof activeList)[number]; lastAt: string | null }> = [];
    for (const conv of convs) {
      if (seen.has(conv.character_id)) continue;
      const ch = byId.get(conv.character_id);
      if (!ch) continue;
      seen.add(conv.character_id);
      result.push({ char: ch, lastAt: conv.last_message_at ?? conv.created_at ?? null });
      if (result.length >= 6) break;
    }
    return result;
  }, [conversations.data?.data, activeList]);

  const quickContactList = useMemo(() => {
    if (recentFriends.length === 0) return activeList.slice(0, 8);
    const recentIds = new Set(recentFriends.map((r) => r.char.id));
    return [
      ...recentFriends.map((r) => r.char),
      ...activeList.filter((c) => !recentIds.has(c.id)),
    ].slice(0, 8);
  }, [recentFriends, activeList]);

  return (
    <div className="space-y-6 animate-fade-in-up">
      <PageHeader
        title="欢迎回到 AI Town"
        subtitle="走进一座持续呼吸的虚拟小镇，与有自己生活的居民相遇"
        icon="🌸"
      />

      {/* 30 秒新手引导（支持跳过与随时重开） */}
      <TownOnboardingTour />

      {/* 老用户首屏续聊：一键回到最近聊过的小镇好友 */}
      {recentFriends.length > 0 && (
        <GlassCard hover={false} className="space-y-3 border-sakura-200/70 bg-white/80">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-sm font-bold text-sakura-600 flex items-center gap-1.5">
              <MessageCircle className="w-4 h-4" />
              继续上次的对话
            </h3>
            <Link to="/characters" className="text-xs text-sakura-500 hover:underline">
              全部居民 →
            </Link>
          </div>
          <div className="flex flex-wrap gap-2">
            {recentFriends.map(({ char: ch, lastAt }) => (
              <Link
                key={ch.id}
                to="/chat/$characterId"
                params={{ characterId: ch.id }}
                className="inline-flex items-center gap-2 pl-1.5 pr-3 py-1.5 rounded-2xl bg-sakura-50/70 border border-sakura-200/70 text-xs text-twilight-700 hover:bg-sakura-100/70 hover:border-sakura-300 transition-all"
              >
                <CharacterAvatar
                  name={ch.name}
                  avatarUrl={ch.avatar_url}
                  themeColor={
                    typeof ch.traits?.favorite_color === "string"
                      ? ch.traits.favorite_color
                      : undefined
                  }
                  occupation={ch.occupation}
                  moodEmoji={ch.mood ? (MOOD_EMOJI[ch.mood] ?? null) : null}
                  size="sm"
                  className="!w-7 !h-7 !rounded-full"
                />
                <span className="font-semibold">{ch.name}</span>
                {lastAt && (
                  <span className="text-[11px] text-twilight-400">
                    · {formatRelativeTime(lastAt)}
                  </span>
                )}
              </Link>
            ))}
          </div>
        </GlassCard>
      )}

      {/* 今日小镇速报（你离开期间的微事件、互动、礼物与日记） */}
      <TownDigestCard />

      {/* 今日初见推荐（性格互补的 3-4 位居民，降低 24 人冷启动门槛） */}
      <RecommendedCharactersCard />

      {/* 沉浸式陪伴主入口（Residents / Town View） */}
      <motion.div
        variants={container}
        initial="hidden"
        animate="show"
        className="grid md:grid-cols-2 gap-5"
      >
        <motion.div variants={item}>
          <Link to="/map">
            <GlassCard className="cursor-pointer h-full group border-sakura-200/70 bg-gradient-to-br from-white/80 to-sakura-50/50">
              <div className="flex items-start justify-between">
                <div className="w-12 h-12 rounded-2xl bg-gradient-to-br from-sakura-400 to-twilight-400 flex items-center justify-center text-white shadow-md group-hover:scale-105 transition-transform">
                  <MapIcon className="w-6 h-6" />
                </div>
                <span className="px-2.5 py-1 rounded-full text-xs bg-sakura-100/80 text-sakura-600 font-medium">
                  实时画布 · 轨迹回放
                </span>
              </div>
              <h2 className="font-bold text-sakura-600 text-xl mt-4">走进 2D 小镇实况</h2>
              <p className="text-sm text-twilight-500 mt-1.5 leading-relaxed">
                查看 12
                处场景昼夜天气与居民动态、拖动时间轴回看你不在时发生的故事，或向居民寄出远方礼物与广场公告。
              </p>
              <div className="mt-4 text-sakura-500 text-sm font-semibold">进入小镇地图 →</div>
            </GlassCard>
          </Link>
        </motion.div>

        <motion.div variants={item}>
          <Link to="/characters">
            <GlassCard className="cursor-pointer h-full group border-sky-soft-200/70 bg-gradient-to-br from-white/80 to-sky-soft-50/50">
              <div className="flex items-start justify-between">
                <div className="w-12 h-12 rounded-2xl bg-gradient-to-br from-sky-soft-400 to-twilight-400 flex items-center justify-center text-white shadow-md group-hover:scale-105 transition-transform">
                  <MessageCircle className="w-6 h-6" />
                </div>
                <span className="px-2.5 py-1 rounded-full text-xs bg-sky-soft-100/80 text-sky-soft-600 font-medium">
                  活跃居民 {characters.data?.total ?? 0} 位
                </span>
              </div>
              <h2 className="font-bold text-sky-soft-600 text-xl mt-4">拜访居民与长期对话</h2>
              <p className="text-sm text-twilight-500 mt-1.5 leading-relaxed">
                小镇日常与大家共享，但 TA
                与你的私人记忆、偏好和约定完全专属（按账号隔离，支持流式回复、语音朗读与记忆自主管理）。
              </p>
              <div className="mt-4 text-sky-soft-500 text-sm font-semibold">选择对话角色 →</div>
            </GlassCard>
          </Link>
        </motion.div>
      </motion.div>

      {/* 活跃居民快捷直达 */}
      {activeList.length > 0 && (
        <GlassCard hover={false} className="space-y-3">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-twilight-600 flex items-center gap-1.5">
              <Sparkles className="w-4 h-4 text-sakura-500" />
              小镇居民快捷联络
            </h3>
            <Link to="/characters" className="text-xs text-sakura-500 hover:underline">
              查看全部 →
            </Link>
          </div>
          <div className="flex flex-wrap gap-2">
            {quickContactList.map((ch) => (
              <Link
                key={ch.id}
                to="/chat/$characterId"
                params={{ characterId: ch.id }}
                className="inline-flex items-center gap-2 pl-1.5 pr-3 py-1 rounded-full bg-white/75 border border-sakura-200/60 text-xs text-twilight-600 hover:bg-sakura-50 hover:border-sakura-300 transition-all"
              >
                <CharacterAvatar
                  name={ch.name}
                  avatarUrl={ch.avatar_url}
                  themeColor={
                    typeof ch.traits?.favorite_color === "string"
                      ? ch.traits.favorite_color
                      : undefined
                  }
                  occupation={ch.occupation}
                  size="sm"
                  className="!w-6 !h-6 !rounded-full"
                />
                <span className="font-medium">{ch.name}</span>
                {ch.occupation && <span className="text-twilight-400">· {ch.occupation}</span>}
              </Link>
            ))}
          </div>
        </GlassCard>
      )}

      {/* 次级小镇状态栏（居民视角温和展示天气与在镇人数；导演视角保留 Tick 与引擎遥测） */}
      <GlassCard hover={false} className="!py-3.5">
        <div className="flex items-center justify-between flex-wrap gap-3 text-xs text-twilight-500">
          <div className="flex items-center gap-3 flex-wrap">
            <span className="font-semibold text-twilight-600 inline-flex items-center gap-1.5">
              <Activity className="w-4 h-4 text-sakura-500" />
              {isDirectorView ? "世界与引擎状态" : "小镇此刻实况"}
            </span>
            {health.data && (
              <>
                <StatusBadge
                  status={health.data.status === "ok" ? "ok" : "error"}
                  label={
                    health.data.status === "ok"
                      ? isDirectorView
                        ? "运行正常"
                        : "小镇运转中"
                      : "稍显忙碌"
                  }
                />
                {isDirectorView && (
                  <span className="inline-flex items-center gap-1">
                    <Clock className="w-3.5 h-3.5 text-sakura-400" />
                    Tick #{health.data.world_tick}
                  </span>
                )}
                <span>
                  {weatherMeta.emoji} 天气：{weatherMeta.label}
                </span>
                <span className="inline-flex items-center gap-1">
                  <Users className="w-3.5 h-3.5 text-sky-soft-400" />
                  在镇 {characters.data?.total ?? 0} 位居民
                </span>
              </>
            )}
          </div>
          {canAccessDirector && isDirectorView && (
            <div className="flex items-center gap-3">
              <Link to="/world" className="text-twilight-400 hover:text-sakura-500">
                世界动态
              </Link>
              <Link to="/admin" className="text-twilight-400 hover:text-sakura-500">
                导演与运维台
              </Link>
            </div>
          )}
        </div>
        {isDirectorView && (health.data?.degraded_reasons?.length ?? 0) > 0 && (
          <div className="mt-3 rounded-xl bg-amber-50/80 border border-amber-200/60 px-3 py-2 text-xs text-amber-700">
            ⚠️ 系统降级运行：{health.data?.degraded_reasons?.join("、")}{" "}
            模块未就绪，世界时钟可能仍在推进但角色行为已停滞。
          </div>
        )}
      </GlassCard>

      {health.isLoading && <SkeletonList count={1} />}
      {health.error && <ErrorDisplay error={health.error} />}
    </div>
  );
}
