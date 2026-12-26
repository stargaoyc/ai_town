import { createFileRoute, Link } from "@tanstack/react-router";
import { useState, useRef, useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { motion } from "framer-motion";
import {
  ArrowLeft,
  Send,
  RotateCw,
  MessageCircle,
  Users,
  Volume2,
  Square,
  Loader2,
} from "lucide-react";
import {
  GlassCard,
  LoadingSpinner,
  ErrorDisplay,
  ProgressBar,
  StatCard,
  EmptyState,
  AnimeButton,
  AnimeInput,
} from "@/components/ui";
import { CharacterAvatar } from "@/components/CharacterAvatar";
import { CharacterArchiveTabs } from "@/components/character/CharacterArchiveTabs";
import { MOOD_EMOJI } from "@/components/map/mapConstants";
import {
  useCharacter,
  useMessages,
  useSendMessage,
  useNearbyCharacters,
  useVoiceStatus,
  queryKeys,
} from "@/lib/queries";
import { useChatSocket } from "@/hooks/useChatSocket";
import { useSpeechPlayer } from "@/hooks/useSpeechPlayer";
import type { Message } from "@/lib/api";
import {
  describeMood,
  describePhoneBattery,
  describeRelationCloseness,
  describeSatiety,
  describeScene,
  describeSocialEnergy,
  describeStamina,
} from "@/lib/companionStatus";
import { useAuthStore } from "@/stores/auth";
import { toast } from "@/stores/toast";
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
  const currentUserId = useAuthStore((s) => s.userId);
  const viewMode = useEffectiveViewMode();
  const isDirectorView = viewMode === "director";
  const { data: character, isLoading, error } = useCharacter(characterId);
  // 消息窗口大小本地递增实现「加载更多」；key 契约不含 limit（禁止增删元素），
  // 扩窗后靠 invalidate 同 key 重取更大窗口
  const [messageLimit, setMessageLimit] = useState(20);
  const { data: messagesData, isFetching: messagesFetching } = useMessages(
    characterId,
    messageLimit,
  );
  const { data: nearbyData } = useNearbyCharacters(characterId);
  const { data: voiceStatus } = useVoiceStatus();
  const sendMessage = useSendMessage();
  const speech = useSpeechPlayer(characterId, (msg) => toast.error(msg));
  const [input, setInput] = useState("");
  const [optimisticMessages, setOptimisticMessages] = useState<Message[]>([]);
  const [wsPending, setWsPending] = useState(false);
  const [safetyNotice, setSafetyNotice] = useState<string | null>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);

  const handleReplyMeta = (
    content: string,
    messageId: string | null | undefined,
    error: string | null | undefined,
  ) => {
    if (
      error === "crisis_safety_routed" ||
      error === "prompt_injection_blocked" ||
      (!messageId && content)
    ) {
      setSafetyNotice(content);
    }
  };

  // WS 实时通道优先，收到回复或错误时再清理乐观消息（避免 500ms 定时清理造成消息闪失）
  const chat = useChatSocket(characterId, {
    onError: (msg) => toast.error(msg || "消息发送失败"),
    onReply: (frame) => handleReplyMeta(frame.content, frame.message_id, frame.error),
    onSettled: () => {
      setWsPending(false);
      setOptimisticMessages([]);
    },
  });
  const queryClient = useQueryClient();

  const messageTimestampMs = (m: Message & { timestamp?: string | null }) => {
    const raw = m.created_at || m.timestamp;
    if (!raw) return 0;
    const ms = new Date(raw).getTime();
    return Number.isNaN(ms) ? 0 : ms;
  };

  // 合并服务端消息和乐观更新的消息，按时间正序排序
  const allMessages = [...(messagesData?.data ?? []), ...optimisticMessages].sort(
    (a, b) => messageTimestampMs(a) - messageTimestampMs(b),
  );

  // 依赖最后一条消息 id 或流式文本变化：加载更多历史不会误拉到底部
  const lastMessageId = allMessages[allMessages.length - 1]?.id;
  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [lastMessageId, chat.streamingContent]);

  // 切换角色参数时清空旧角色临时聊天态，避免跨角色跳转（如点击同场景邻里）串台
  useEffect(() => {
    setInput("");
    setOptimisticMessages([]);
    setWsPending(false);
    setSafetyNotice(null);
    setMessageLimit(20);
  }, [characterId]);

  useEffect(() => {
    if (messageLimit > 20) {
      queryClient.invalidateQueries({ queryKey: queryKeys.messages(characterId) });
    }
  }, [messageLimit, characterId, queryClient]);

  const hasMoreMessages = (messagesData?.data.length ?? 0) >= messageLimit;
  const loadMoreMessages = () => {
    setMessageLimit((n) => n + 20);
  };

  const handleSend = () => {
    if (!input.trim()) return;
    const content = input.trim();

    // 乐观更新：立即显示用户消息
    const optimisticMsg: Message = {
      id: `temp-${Date.now()}`,
      conversation_id: "",
      sender: "user",
      content,
      created_at: new Date().toISOString(),
    };
    setOptimisticMessages((prev) => [...prev, optimisticMsg]);

    if (chat.status === "open" && chat.send(content)) {
      setWsPending(true);
    } else {
      sendMessage.mutate(
        { characterId, userId: currentUserId ?? "web_user", content },
        {
          onSuccess: (res) => {
            handleReplyMeta(res.data.content, res.data.message_id, res.data.error);
            setOptimisticMessages((prev) => prev.filter((m) => m.id !== optimisticMsg.id));
          },
          onError: () => {
            setOptimisticMessages((prev) => prev.filter((m) => m.id !== optimisticMsg.id));
            setInput((cur) => (cur.trim() ? cur : content));
            toast.error("消息发送失败，已为你保留草稿");
          },
        },
      );
    }
    setInput("");
  };

  const handleCancelGeneration = () => {
    if (chat.cancel()) {
      setWsPending(false);
      setOptimisticMessages([]);
    }
  };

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
          <h3 className="font-semibold text-sakura-600 mb-4 flex items-center gap-2 text-lg flex-wrap">
            <MessageCircle className="w-5 h-5" /> 快捷对话
            <Link
              to="/chat/$characterId"
              params={{ characterId }}
              className="text-xs font-medium text-sakura-500 hover:underline ml-1"
            >
              前往完整沉浸对话页（记忆抽屉 / 破冰话题 / 语音）→
            </Link>
            {/* 连接状态可见化——open=WS 实时，其余为 REST 兜底 */}
            <span
              className={`text-xs px-2 py-0.5 rounded-full ml-auto ${
                chat.status === "open"
                  ? "bg-emerald-100/70 text-emerald-600"
                  : "bg-amber-100/70 text-amber-600"
              }`}
            >
              {chat.status === "open" ? "实时连接" : "轮询模式"}
            </span>
          </h3>
          {hasMoreMessages && (
            <div className="flex justify-center mb-3">
              <AnimeButton
                variant="secondary"
                disabled={messagesFetching}
                onClick={loadMoreMessages}
                className="text-sm px-4 py-1.5"
              >
                {messagesFetching ? "加载中..." : "加载更多"}
              </AnimeButton>
            </div>
          )}
          {safetyNotice && (
            <div className="mb-3 px-4 py-3 rounded-2xl bg-amber-50/95 border border-amber-300 text-xs text-amber-900 leading-relaxed whitespace-pre-line flex items-start justify-between gap-2">
              <span>{safetyNotice}</span>
              <button
                type="button"
                onClick={() => setSafetyNotice(null)}
                className="text-amber-700 hover:underline shrink-0"
              >
                关闭
              </button>
            </div>
          )}
          <div className="space-y-2 mb-4 max-h-96 overflow-y-auto pr-2">
            {allMessages.length === 0 && (
              <EmptyState icon="💌" title="暂无消息" subtitle="发送第一条消息开始对话吧" />
            )}
            {allMessages.map((msg) => {
              const displayContent = cleanCQCodes(msg.content);
              if (!displayContent) return null;
              return (
                <motion.div
                  key={msg.id}
                  initial={{ opacity: 0, y: 10 }}
                  animate={{ opacity: 1, y: 0 }}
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
                  <span>{displayContent}</span>
                  {voiceStatus?.enabled && msg.sender === "character" && (
                    <button
                      type="button"
                      onClick={() => speech.toggleSpeak(msg.id, displayContent)}
                      title={speech.playingId === msg.id ? "停止朗读" : "朗读回复"}
                      className="inline-flex items-center gap-0.5 ml-2 align-middle text-[11px] text-sky-soft-600/80 hover:text-sakura-500 transition-colors"
                    >
                      {speech.loadingId === msg.id ? (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      ) : speech.playingId === msg.id ? (
                        <Square className="w-3 h-3 text-sakura-500" />
                      ) : (
                        <Volume2 className="w-3 h-3" />
                      )}
                    </button>
                  )}
                </motion.div>
              );
            })}
            {chat.streamingContent !== null && (
              <div className="p-3 rounded-2xl text-sm bg-gradient-to-r from-sky-soft-100 to-sky-soft-200/60 text-sky-soft-700 mr-8 rounded-tl-sm border border-sky-soft-200/60">
                {chat.streamingContent || <span className="text-twilight-300">正在输入……</span>}
                <span className="inline-block w-1.5 h-3.5 ml-0.5 align-middle bg-sakura-400 animate-pulse rounded-sm" />
              </div>
            )}
            <div ref={messagesEndRef} />
          </div>
          <div className="flex gap-2">
            <AnimeInput
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && !e.nativeEvent.isComposing && handleSend()}
              placeholder="输入消息..."
              className="flex-1 text-sm"
            />
            {wsPending || chat.streamingContent !== null ? (
              <AnimeButton
                onClick={handleCancelGeneration}
                variant="danger"
                className="px-3.5 text-xs shrink-0 flex items-center gap-1"
              >
                <Square className="w-3.5 h-3.5 fill-current" />
                停止生成
              </AnimeButton>
            ) : (
              <AnimeButton
                onClick={handleSend}
                disabled={wsPending || sendMessage.isPending || !input.trim()}
                className="px-4"
              >
                <Send className="w-4 h-4" />
              </AnimeButton>
            )}
          </div>
        </GlassCard>
      </motion.div>

      <motion.div variants={item}>
        <CharacterArchiveTabs characterId={characterId} />
      </motion.div>
    </motion.div>
  );
}
