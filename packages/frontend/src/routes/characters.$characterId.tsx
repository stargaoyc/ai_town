import { createFileRoute, Link } from "@tanstack/react-router";
import { motion } from "framer-motion";
import { ArrowLeft, RotateCw, MessageCircle, Users } from "lucide-react";
import {
  GlassCard,
  LoadingSpinner,
  ErrorDisplay,
  ProgressBar,
  StatCard,
  EmptyState,
} from "@/components/ui";
import { CharacterAvatar } from "@/components/CharacterAvatar";
import { CharacterArchiveTabs } from "@/components/character/CharacterArchiveTabs";
import { MOOD_EMOJI } from "@/components/map/mapConstants";
import { useCharacter, useMessages, useNearbyCharacters } from "@/lib/queries";
import {
  describeMood,
  describePhoneBattery,
  describeRelationCloseness,
  describeSatiety,
  describeScene,
  describeSocialEnergy,
  describeStamina,
} from "@/lib/companionStatus";
import { useEffectiveViewMode } from "@/stores/viewMode";

export const Route = createFileRoute("/characters/$characterId")({
  component: CharacterDetailPage,
});

const container = {
  hidden: { opacity: 0 },
  show: { opacity: 1, transition: { staggerChildren: 0.08 } },
};

const item = {
  hidden: { opacity: 0, y: 16 },
  show: { opacity: 1, y: 0 },
};

// CQ 码清理正则：匹配 [CQ:xxx,data=...] 格式
const CQ_CODE_PATTERN = /\[CQ:[^\]]+\]/g;

function cleanCQCodes(text: string): string {
  if (!text) return "";
  return text.replace(CQ_CODE_PATTERN, "").trim();
}

function CharacterDetailPage() {
  const { characterId } = Route.useParams();
  const viewMode = useEffectiveViewMode();
  const isDirectorView = viewMode === "director";
  const { data: character, isLoading, error } = useCharacter(characterId);
  // 档案页仅做只读「最近对话预览」，不再建立第二条 /ws/chat 连接（消除双页互踢与能力分裂）
  const { data: messagesData } = useMessages(characterId, 5);
  const { data: nearbyData } = useNearbyCharacters(characterId);

  // 过滤无痕对话轮次，确保私密倾诉不意外暴露在角色档案总览预览卡中
  const recentMessages = (messagesData?.data ?? []).filter((m) => !m.incognito).slice(-3);

  if (isLoading) return <LoadingSpinner />;
  if (error) return <ErrorDisplay error={error} />;
  if (!character) return <EmptyState title="角色不存在" />;

  const state = character.state
    ? {
        location: character.state.location,
        stamina: character.state.stamina ?? 0,
        satiety: character.state.satiety ?? 0,
        mood: character.state.mood,
        money: character.state.money ?? 0,
        phone_battery: character.state.phone_battery ?? 0,
        social_energy: character.state.social_energy ?? 0,
        current_action: character.state.current_action,
        version: character.state.version ?? 0,
      }
    : undefined;

  return (
    <motion.div variants={container} initial="hidden" animate="show" className="space-y-6">
      <motion.div variants={item}>
        <Link
          to="/characters"
          className="inline-flex items-center gap-1.5 text-sm text-twilight-400 hover:text-sakura-600 transition-colors px-3 py-1.5 rounded-xl bg-white/40 hover:bg-white/60 w-fit"
        >
          <ArrowLeft className="w-4 h-4" />
          返回列表
        </Link>
      </motion.div>

      <motion.div variants={item}>
        <GlassCard>
          <div className="flex items-center gap-4 flex-wrap">
            <CharacterAvatar
              name={character.name}
              avatarUrl={character.avatar_url}
              themeColor={
                typeof character.traits?.favorite_color === "string"
                  ? character.traits.favorite_color
                  : undefined
              }
              occupation={character.occupation}
              moodEmoji={state?.mood ? (MOOD_EMOJI[state.mood] ?? null) : null}
              size="lg"
            />
            <div className="flex-1 min-w-0">
              <div className="flex items-center justify-between gap-3 flex-wrap">
                <h1 className="text-2xl font-bold text-sakura-600">{character.name}</h1>
                <Link
                  to="/chat/$characterId"
                  params={{ characterId }}
                  className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-gradient-to-r from-sakura-400 to-sakura-500 text-white text-xs font-semibold shadow-sm hover:shadow-md transition-all shrink-0"
                >
                  <MessageCircle className="w-3.5 h-3.5" />
                  进入沉浸对话页（含记忆抽屉与语音）→
                </Link>
              </div>
              <p className="text-twilight-400 mt-1">
                {character.age ? `${character.age}岁 · ` : ""}
                {character.occupation ?? "未知职业"}
              </p>
              {character.backstory && (
                <p className="text-sm text-twilight-300 mt-2 line-clamp-2">{character.backstory}</p>
              )}
              {Array.isArray(character.traits?.evolved_traits) &&
                character.traits.evolved_traits.length > 0 && (
                  <div className="flex flex-wrap gap-1.5 mt-2">
                    {(character.traits.evolved_traits as string[]).map((trait) => (
                      <span
                        key={trait}
                        className="px-2 py-0.5 rounded-full text-[11px] bg-sakura-50 text-sakura-600 border border-sakura-200/70"
                      >
                        🌱 成长：{trait}
                      </span>
                    ))}
                  </div>
                )}
            </div>
          </div>
        </GlassCard>
      </motion.div>

      {state && (
        <motion.div variants={item}>
          <GlassCard>
            <h3 className="font-semibold text-sakura-600 mb-4 flex items-center gap-2 text-lg">
              <span>{isDirectorView ? "📊" : "🌿"}</span>
              {isDirectorView ? "实时状态" : "TA 的此刻状态"}
            </h3>
            {isDirectorView ? (
              <>
                <div className="grid grid-cols-2 md:grid-cols-4 gap-4 mb-6">
                  <StatCard title="位置" value={state.location ?? "未知"} icon="📍" />
                  <StatCard title="情绪" value={state.mood ?? "calm"} icon="😊" color="twilight" />
                  <StatCard title="金钱" value={`¥${state.money}`} icon="💰" color="sky" />
                  <StatCard
                    title="当前行为"
                    value={String(
                      state.current_action?.action_name ?? state.current_action?.action_id ?? "无",
                    )}
                    icon="🎯"
                    color="sakura"
                  />
                </div>
                <div className="space-y-4">
                  <div>
                    <div className="flex justify-between text-sm mb-1.5">
                      <span className="text-twilight-400 flex items-center gap-1.5">
                        <RotateCw className="w-3.5 h-3.5" /> 体力
                      </span>
                      <span className="text-sakura-600 font-medium">{state.stamina}/100</span>
                    </div>
                    <ProgressBar value={state.stamina} color="sakura" />
                  </div>
                  <div>
                    <div className="flex justify-between text-sm mb-1.5">
                      <span className="text-twilight-400">🍽️ 饱腹度</span>
                      <span className="text-sky-soft-500 font-medium">{state.satiety}/100</span>
                    </div>
                    <ProgressBar value={state.satiety} color="sky" />
                  </div>
                  <div>
                    <div className="flex justify-between text-sm mb-1.5">
                      <span className="text-twilight-400">💬 社交能量</span>
                      <span className="text-twilight-500 font-medium">
                        {state.social_energy}/100
                      </span>
                    </div>
                    <ProgressBar value={state.social_energy} color="twilight" />
                  </div>
                  <div>
                    <div className="flex justify-between text-sm mb-1.5">
                      <span className="text-twilight-400">📱 手机电量</span>
                      <span className="text-sakura-600 font-medium">{state.phone_battery}%</span>
                    </div>
                    <ProgressBar value={state.phone_battery} color="sakura" />
                  </div>
                </div>
              </>
            ) : (
              <>
                <div className="grid grid-cols-2 md:grid-cols-3 gap-3 mb-4">
                  <StatCard title="所在去处" value={describeScene(state.location)} icon="📍" />
                  <StatCard
                    title="此刻心情"
                    value={describeMood(state.mood)}
                    icon={MOOD_EMOJI[state.mood ?? ""] ?? "😌"}
                    color="twilight"
                  />
                  <StatCard
                    title="正在做的事"
                    value={String(
                      state.current_action?.action_name ??
                        state.current_action?.action_id ??
                        "自在小憩",
                    )}
                    icon="🎯"
                    color="sakura"
                  />
                </div>
                <div className="grid grid-cols-2 md:grid-cols-4 gap-2.5 text-xs">
                  <div className="rounded-xl bg-white/55 border border-white/60 px-3 py-2.5">
                    <div className="text-twilight-400 mb-1 flex items-center gap-1">
                      <RotateCw className="w-3 h-3" /> 精神状态
                    </div>
                    <div className="font-semibold text-sakura-600">
                      {describeStamina(state.stamina).label}
                    </div>
                  </div>
                  <div className="rounded-xl bg-white/55 border border-white/60 px-3 py-2.5">
                    <div className="text-twilight-400 mb-1">🍽️ 胃口感受</div>
                    <div className="font-semibold text-sky-soft-600">
                      {describeSatiety(state.satiety).label}
                    </div>
                  </div>
                  <div className="rounded-xl bg-white/55 border border-white/60 px-3 py-2.5">
                    <div className="text-twilight-400 mb-1">💬 社交意愿</div>
                    <div className="font-semibold text-twilight-600">
                      {describeSocialEnergy(state.social_energy).label}
                    </div>
                  </div>
                  <div className="rounded-xl bg-white/55 border border-white/60 px-3 py-2.5">
                    <div className="text-twilight-400 mb-1">📱 手机状态</div>
                    <div className="font-semibold text-sakura-600">
                      {describePhoneBattery(state.phone_battery).label}
                    </div>
                  </div>
                </div>
              </>
            )}
          </GlassCard>
        </motion.div>
      )}

      {/* 同场景其他角色（多智能体交互可见性） */}
      {nearbyData && nearbyData.data.length > 0 && (
        <motion.div variants={item}>
          <GlassCard>
            <h3 className="font-semibold text-sakura-600 mb-3 flex items-center gap-2 text-lg">
              <Users className="w-5 h-5" /> 场景中的其他角色
              <span className="text-xs text-twilight-400 font-normal ml-2">
                共 {nearbyData.total} 人 · 位置：
                {isDirectorView
                  ? (nearbyData.location ?? "未知")
                  : describeScene(nearbyData.location, "未知")}
              </span>
            </h3>
            <p className="text-xs text-twilight-400 mb-3">
              {isDirectorView
                ? "他们可能在下一个 Tick 互相发起对话，关系强度会随交流增加"
                : "同在一个场景里的街坊，随时可能会自然聊上几句"}
            </p>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              {nearbyData.data.map((n) => (
                <div
                  key={n.id}
                  className="rounded-xl bg-white/40 border border-white/40 p-3 hover:bg-white/60 transition-colors"
                >
                  <div className="flex items-center justify-between gap-2 mb-1.5">
                    <Link
                      to="/characters/$characterId"
                      params={{ characterId: n.id }}
                      className="text-sm font-semibold text-twilight-600 hover:text-sakura-600 transition-colors"
                    >
                      {n.name}
                    </Link>
                    <span className="text-xs px-2 py-0.5 rounded-full bg-sakura-50/60 border border-sakura-200/50 text-sakura-600">
                      {isDirectorView
                        ? n.relationship_type
                        : describeRelationCloseness(n.relationship_type, n.strength)}
                    </span>
                  </div>
                  <div className="text-xs text-twilight-400 mb-2 line-clamp-1">
                    性格：{n.personality || "未知"}
                  </div>
                  <div className="flex items-center gap-2 text-xs text-twilight-400">
                    {n.current_action_name && (
                      <span className="text-twilight-500">正在：{n.current_action_name}</span>
                    )}
                    {n.mood && (
                      <span>· 情绪：{isDirectorView ? n.mood : describeMood(n.mood)}</span>
                    )}
                  </div>
                  {isDirectorView && (
                    <div className="mt-2">
                      <div className="flex justify-between text-xs mb-1">
                        <span className="text-twilight-400">关系强度</span>
                        <span className="text-sakura-600 font-medium">{n.strength}/100</span>
                      </div>
                      <ProgressBar value={n.strength ?? 0} color="sakura" />
                    </div>
                  )}
                </div>
              ))}
            </div>
          </GlassCard>
        </motion.div>
      )}

      <motion.div variants={item}>
        <GlassCard>
          <div className="flex items-center justify-between gap-3 flex-wrap mb-4">
            <h3 className="font-semibold text-sakura-600 flex items-center gap-2 text-lg">
              <MessageCircle className="w-5 h-5" /> 最近对话
            </h3>
            <Link
              to="/chat/$characterId"
              params={{ characterId }}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl bg-gradient-to-r from-sakura-400 to-sakura-500 text-white text-xs font-semibold shadow-sm hover:shadow-md transition-all"
            >
              <MessageCircle className="w-3.5 h-3.5" />
              继续沉浸对话（记忆抽屉 / 破冰 / 语音）→
            </Link>
          </div>
          {recentMessages.length === 0 ? (
            <EmptyState
              icon="💌"
              title={`还没有和 ${character.name} 聊过天`}
              subtitle="前往沉浸对话页，使用动态破冰话题开启你们的第一段专属记忆吧"
            />
          ) : (
            <div className="space-y-2">
              {recentMessages.map((msg) => {
                const displayContent = cleanCQCodes(msg.content);
                if (!displayContent) return null;
                return (
                  <div
                    key={msg.id}
                    className={`p-3 rounded-2xl text-sm ${
                      msg.sender === "user"
                        ? "bg-gradient-to-r from-sakura-100 to-sakura-200/50 text-sakura-700 ml-8 rounded-tr-sm"
                        : msg.sender === "character"
                          ? "bg-gradient-to-r from-sky-soft-100 to-sky-soft-200/50 text-sky-soft-600 mr-8 rounded-tl-sm"
                          : "bg-white/50 text-twilight-500"
                    }`}
                  >
                    {msg.share_type && (
                      <span className="inline-block mr-1.5 px-1.5 py-0.5 rounded-md text-[10px] font-medium bg-gradient-to-r from-sakura-400 to-twilight-400 text-white align-middle">
                        分享
                      </span>
                    )}
                    <span className="line-clamp-2">{displayContent}</span>
                  </div>
                );
              })}
            </div>
          )}
        </GlassCard>
      </motion.div>

      <motion.div variants={item}>
        <CharacterArchiveTabs characterId={characterId} />
      </motion.div>
    </motion.div>
  );
}
