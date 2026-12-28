import { createFileRoute, Link } from "@tanstack/react-router";
import { useState, useRef, useEffect } from "react";
import { motion } from "framer-motion";
import {
  Send,
  User,
  ArrowLeft,
  MessageCircle,
  Volume2,
  Square,
  Loader2,
  Brain,
  Mic,
  MicOff,
  HeartHandshake,
  Sparkles,
  X,
  BookOpen,
  EyeOff,
} from "lucide-react";
import { GlassCard, LoadingSpinner } from "@/components/ui";
import { CharacterAvatar } from "@/components/CharacterAvatar";
import { MemoryCuesChip } from "@/components/chat/MemoryCuesChip";
import { UserMemoryDrawer } from "@/components/chat/UserMemoryDrawer";
import { MOOD_EMOJI } from "@/components/map/mapConstants";
import { describeScene } from "@/lib/companionStatus";
import {
  useCharacter,
  useMessages,
  useSendMessage,
  useTownDigest,
  useVoiceStatus,
} from "@/lib/queries";
import { useAuthStore } from "@/stores/auth";
import { useChatSocket } from "@/hooks/useChatSocket";
import { useSpeechPlayer } from "@/hooks/useSpeechPlayer";
import { useVoiceInput } from "@/hooks/useVoiceInput";

export const Route = createFileRoute("/chat/$characterId")({
  component: ChatPage,
  validateSearch: (search: Record<string, unknown>): { starter?: string } => {
    const raw = typeof search.starter === "string" ? search.starter.trim() : "";
    return raw ? { starter: raw.slice(0, 200) } : {};
  },
  loader: ({ params }) => ({ characterId: params.characterId }),
});

const WELLBEING_TURN_THRESHOLD = 30;
const WELLBEING_DURATION_MS = 90 * 60 * 1000;

const CQ_CODE_PATTERN = /\[CQ:[^\]]+\]/g;

function cleanCQCodes(text: string): string {
  if (!text) return "";
  return text.replace(CQ_CODE_PATTERN, "").trim();
}

function buildIcebreakers(
  name: string,
  occupation?: string | null,
  location?: string | null,
  activeEventName?: string | null,
): string[] {
  const prompts: string[] = [];
  if (activeEventName) {
    prompts.push(`听说小镇最近正在办「${activeEventName}」，你去凑热闹了吗？`);
  }
  if (location && location !== "home") {
    prompts.push(`看你现在正好在${describeScene(location, location)}，那边今天氛围怎么样？`);
  }
  if (occupation) {
    prompts.push(`最近做「${occupation}」有没有遇到什么有意思的小事？`);
  }
  prompts.push(`${name}，今天过得怎么样？有什么想聊聊的吗？`);
  prompts.push(`刚来小镇没多久，你最推荐我去哪个角落逛逛？`);
  return prompts.slice(0, 3);
}

function ChatPage() {
  const { characterId } = Route.useParams();
  const { starter } = Route.useSearch();
  const userId = useAuthStore((s) => s.userId);
  const [messageLimit, setMessageLimit] = useState(30);
  const [sessionTurns, setSessionTurns] = useState(0);
  const [wellbeingReminderVisible, setWellbeingReminderVisible] = useState(false);
  const [wellbeingDismissed, setWellbeingDismissed] = useState(false);
  const { data: character } = useCharacter(characterId);
  const { data: digest } = useTownDigest(24);
  const { data: messages, isLoading, isFetching } = useMessages(characterId, messageLimit);
  const { data: voiceStatus } = useVoiceStatus();
  const sendMutation = useSendMessage();
  const [wsPending, setWsPending] = useState(false);
  const [optimisticText, setOptimisticText] = useState<string | null>(null);
  const pendingWsDraftRef = useRef<string | null>(null);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [safetyNotice, setSafetyNotice] = useState<{
    kind: "crisis" | "guard";
    content: string;
  } | null>(null);
  const [memoryDrawerOpen, setMemoryDrawerOpen] = useState(false);
  const [incognitoMode, setIncognitoMode] = useState(false);
  const speech = useSpeechPlayer(characterId, (msg) => setErrorBanner(msg));
  const voiceInput = useVoiceInput((spoken) => {
    setInput((prev) => (prev ? `${prev} ${spoken}` : spoken));
  });
  const handleReplyMeta = (
    content: string,
    messageId: string | null | undefined,
    error: string | null | undefined,
  ) => {
    if (error === "crisis_safety_routed") {
      setSafetyNotice({ kind: "crisis", content });
    } else if (error === "prompt_injection_blocked" || (!messageId && content)) {
      setSafetyNotice({ kind: "guard", content });
    }
  };
  const {
    status: wsStatus,
    send: wsSend,
    cancel: wsCancel,
    streamingContent,
  } = useChatSocket(characterId, {
    onError: (msg) => {
      setErrorBanner(msg);
      // WebSocket 发送失败/限流/断连时若输入框为空，自动回填草稿防止长文本丢失
      const draft = pendingWsDraftRef.current;
      if (draft) {
        pendingWsDraftRef.current = null;
        setInput((prev) => (prev.trim() ? prev : draft));
      }
    },
    onReply: (frame) => {
      pendingWsDraftRef.current = null;
      handleReplyMeta(frame.content, frame.message_id, frame.error);
    },
    onSettled: () => {
      pendingWsDraftRef.current = null;
      setWsPending(false);
      setOptimisticText(null);
    },
  });
  const [input, setInput] = useState(starter ?? "");
  const bottomRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  // 长时陪伴温和休息提示（停留满 90 分钟或单会话发送满 30 轮触发，可一键关闭且不阻断聊天）
  useEffect(() => {
    if (wellbeingDismissed) return;
    const timer = window.setTimeout(() => {
      setWellbeingReminderVisible(true);
    }, WELLBEING_DURATION_MS);
    return () => window.clearTimeout(timer);
  }, [wellbeingDismissed]);

  useEffect(() => {
    if (!wellbeingDismissed && sessionTurns >= WELLBEING_TURN_THRESHOLD) {
      setWellbeingReminderVisible(true);
    }
  }, [sessionTurns, wellbeingDismissed]);

  // 输入框随内容多行自适应增高（上限 max-h-32）
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 128)}px`;
  }, [input]);

  // 切换角色参数时清空旧角色临时聊天态；若携带地图活故事 starter 则自动预填方便微调发送
  useEffect(() => {
    setInput(starter ?? "");
    setMessageLimit(30);
    setWsPending(false);
    setOptimisticText(null);
    pendingWsDraftRef.current = null;
    setErrorBanner(null);
    setSafetyNotice(null);
    setMemoryDrawerOpen(false);
    setIncognitoMode(false);
    if (starter) {
      textareaRef.current?.focus();
    }
  }, [characterId, starter]);

  // 后端 GET /characters/{id}/messages 已按时间正序（旧到新）返回，直接展示无需反转
  const allMessages = messages?.data ?? [];
  const lastMessageId = allMessages[allMessages.length - 1]?.id;

  // 仅当最新一条消息变化、乐观发送或流式增量更新时滚到底部；加载更早历史不打断阅读位置
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [lastMessageId, optimisticText, streamingContent]);

  const isSending = wsPending || sendMutation.isPending;

  const sendContent = (rawText: string) => {
    const text = rawText.trim();
    if (!text || !userId || isSending) return;
    setErrorBanner(null);
    // 优先走 WebSocket，WS 离线时允许平滑降级至 REST（均透传本轮无痕模式开关）
    const sent = wsSend(text, { incognito: incognitoMode });
    if (sent) {
      pendingWsDraftRef.current = text;
      setWsPending(true);
      setOptimisticText(text);
    } else {
      setOptimisticText(text);
      sendMutation.mutate(
        { characterId, userId, content: text, incognito: incognitoMode },
        {
          onSuccess: (res) =>
            handleReplyMeta(res.data.content, res.data.message_id, res.data.error),
          onError: (err) => {
            setErrorBanner(err instanceof Error ? err.message : "发送失败");
            // 发送失败且输入框为空时自动回填草稿，防止长文本丢失
            setInput((prev) => (prev.trim() ? prev : text));
          },
          onSettled: () => setOptimisticText(null),
        },
      );
    }
    setInput("");
    setSessionTurns((n) => n + 1);
  };

  const handleSend = () => sendContent(input);

  const handleCancelGeneration = () => {
    if (wsCancel()) {
      pendingWsDraftRef.current = null;
      setWsPending(false);
      setOptimisticText(null);
    }
  };

  const icebreakers = buildIcebreakers(
    character?.name ?? "你",
    character?.occupation,
    character?.state?.location,
    digest?.active_events?.[0]?.name,
  );

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      handleSend();
    }
  };

  const formatMessageTime = (m: { created_at?: string | null; timestamp?: string | null }) => {
    const raw = m.created_at || m.timestamp;
    if (!raw) return "";
    const date = new Date(raw);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
    });
  };

  return (
    <div className="flex flex-col h-[calc(100vh-6rem)] animate-fade-in-up">
      <div className="flex items-center gap-3 mb-4">
        <Link to="/characters" className="p-2 rounded-xl hover:bg-white/40 transition-colors">
          <ArrowLeft className="w-5 h-5 text-twilight-500" />
        </Link>
        {character && (
          <CharacterAvatar
            name={character.name}
            avatarUrl={character.avatar_url}
            themeColor={
              typeof character.traits?.favorite_color === "string"
                ? character.traits.favorite_color
                : undefined
            }
            occupation={character.occupation}
            moodEmoji={character.state?.mood ? (MOOD_EMOJI[character.state.mood] ?? null) : null}
            size="sm"
          />
        )}
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 min-w-0">
            <h1 className="text-lg font-semibold text-twilight-600 truncate">
              {character ? `与 ${character.name} 对话` : "与角色对话"}
            </h1>
            <span className="hidden sm:inline-flex items-center px-1.5 py-0.5 rounded-md text-[10px] bg-white/60 text-twilight-400 border border-white/60 shrink-0">
              虚拟 AI 居民
            </span>
          </div>
          <p className="text-xs text-twilight-400">
            {wsStatus === "open"
              ? "实时连接 · AI 虚拟陪伴（非真实人类）"
              : wsStatus === "connecting"
                ? "连接中（支持 HTTP 发送）"
                : "离线（将通过 HTTP 发送）"}
          </p>
        </div>
        <Link
          to="/characters/$characterId"
          params={{ characterId }}
          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-xl text-xs font-medium border bg-white/60 text-twilight-500 border-white/60 hover:text-sakura-600 transition-colors"
          title="查看角色档案、日记与计划"
        >
          <BookOpen className="w-3.5 h-3.5" />
          <span className="hidden sm:inline">档案</span>
        </Link>
        <button
          type="button"
          onClick={() => setMemoryDrawerOpen((prev) => !prev)}
          className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-xl text-xs font-medium border transition-colors ${
            memoryDrawerOpen
              ? "bg-sakura-100 text-sakura-600 border-sakura-300"
              : "bg-white/60 text-twilight-500 border-white/60 hover:text-sakura-600"
          }`}
          title="查看或遗忘对方记下的关于你的事实"
        >
          <Brain className="w-3.5 h-3.5" />
          TA 的记忆
        </button>
        <span
          className={`px-2 py-0.5 rounded-full text-xs font-medium border ${
            wsStatus === "open"
              ? "bg-green-100 text-green-600 border-green-200"
              : "bg-amber-50 text-amber-600 border-amber-200"
          }`}
        >
          {wsStatus === "open" ? "在线" : "降级"}
        </span>
      </div>

      {userId && (
        <UserMemoryDrawer
          open={memoryDrawerOpen}
          characterId={characterId}
          userId={userId}
          onClose={() => setMemoryDrawerOpen(false)}
        />
      )}

      {errorBanner && (
        <div className="mb-3 px-4 py-2 rounded-xl bg-red-50/90 border border-red-200 text-xs text-red-600 flex items-center justify-between gap-2">
          <span>{errorBanner}</span>
          <button
            type="button"
            onClick={() => setErrorBanner(null)}
            aria-label="关闭错误提示"
            className="p-0.5 rounded-lg hover:bg-red-100/80 shrink-0"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {wellbeingReminderVisible && !wellbeingDismissed && (
        <div className="mb-3 px-4 py-2.5 rounded-2xl bg-sky-soft-50/90 border border-sky-soft-200/70 text-xs text-twilight-600 flex items-center justify-between gap-2">
          <span>
            🌿 已经在小镇聊了好一会儿啦，记得起身喝口水、眺望窗外休息几分钟，居民们会一直等你回来。
          </span>
          <button
            type="button"
            onClick={() => {
              setWellbeingDismissed(true);
              setWellbeingReminderVisible(false);
            }}
            aria-label="关闭休息提醒"
            className="p-1 rounded-lg text-twilight-400 hover:bg-white/70 hover:text-twilight-600 shrink-0"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {safetyNotice && (
        <div
          className={`mb-3 px-4 py-3 rounded-2xl border text-xs leading-relaxed whitespace-pre-line ${
            safetyNotice.kind === "crisis"
              ? "bg-amber-50/95 border-amber-300 text-amber-900 shadow-sm"
              : "bg-rose-50/90 border-rose-200 text-rose-700"
          }`}
        >
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-start gap-2">
              {safetyNotice.kind === "crisis" && (
                <HeartHandshake className="w-4 h-4 text-amber-600 shrink-0 mt-0.5" />
              )}
              <div>{safetyNotice.content}</div>
            </div>
            <button
              type="button"
              onClick={() => setSafetyNotice(null)}
              aria-label="关闭提示"
              className="p-1 rounded-lg hover:bg-black/5 shrink-0"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>
      )}

      <GlassCard hover={false} className="flex-1 overflow-y-auto mb-4 p-4">
        {isLoading && <LoadingSpinner text="加载历史消息..." />}
        {!isLoading && allMessages.length >= messageLimit && (
          <div className="flex justify-center mb-3">
            <button
              type="button"
              disabled={isFetching}
              onClick={() => setMessageLimit((prev) => prev + 30)}
              className="px-3.5 py-1 rounded-full text-xs bg-white/75 border border-sakura-200/70 text-twilight-500 hover:text-sakura-600 hover:bg-sakura-50/70 transition-colors disabled:opacity-50"
            >
              {isFetching ? "加载中..." : "加载更早的对话"}
            </button>
          </div>
        )}
        {!isLoading && allMessages.length === 0 && !optimisticText && (
          <div className="flex flex-col items-center justify-center h-full text-twilight-400 px-4">
            <MessageCircle className="w-12 h-12 mb-3 opacity-40" />
            <p className="text-sm font-medium text-twilight-600">
              和 {character?.name ?? "小镇居民"} 开启第一段对话吧
            </p>
            <p className="text-xs text-twilight-400 mt-1 mb-4">点击下方灵感话题直接破冰</p>
            <div className="flex flex-col gap-2 w-full max-w-md">
              {icebreakers.map((prompt) => (
                <button
                  key={prompt}
                  type="button"
                  disabled={!userId || isSending}
                  onClick={() => sendContent(prompt)}
                  className="text-left px-3.5 py-2.5 rounded-2xl bg-white/75 border border-sakura-200/60 hover:border-sakura-400 hover:bg-sakura-50/70 text-xs text-twilight-600 transition-all flex items-center gap-2 disabled:opacity-50"
                >
                  <Sparkles className="w-3.5 h-3.5 text-sakura-400 shrink-0" />
                  <span>{prompt}</span>
                </button>
              ))}
            </div>
          </div>
        )}
        <div className="space-y-4">
          {allMessages.map((m) => (
            <motion.div
              key={m.id}
              initial={{ opacity: 0, y: 10 }}
              animate={{ opacity: 1, y: 0 }}
              className={`flex gap-3 ${m.sender === "user" ? "flex-row-reverse" : ""}`}
            >
              {m.sender === "user" ? (
                <div className="w-8 h-8 rounded-xl flex items-center justify-center shrink-0 bg-gradient-to-br from-sky-soft-300 to-sky-soft-500 text-white">
                  <User className="w-4 h-4" />
                </div>
              ) : (
                <CharacterAvatar
                  name={character?.name ?? "居民"}
                  avatarUrl={character?.avatar_url}
                  themeColor={
                    typeof character?.traits?.favorite_color === "string"
                      ? character.traits.favorite_color
                      : undefined
                  }
                  occupation={character?.occupation}
                  size="sm"
                  className="!w-8 !h-8 !rounded-xl shrink-0"
                />
              )}
              <div className={`max-w-[75%] ${m.sender === "user" ? "items-end" : "items-start"}`}>
                <div
                  className={`px-4 py-2.5 rounded-2xl text-sm leading-relaxed ${
                    m.sender === "user"
                      ? "bg-gradient-to-r from-sky-soft-400 to-sky-soft-500 text-white rounded-tr-md"
                      : "bg-white/70 text-twilight-600 rounded-tl-md border border-white/40"
                  }`}
                >
                  {m.share_type && (
                    <span className="inline-block mr-2 px-1.5 py-0.5 rounded-md text-[10px] font-medium bg-gradient-to-r from-sakura-400 to-twilight-400 text-white align-middle">
                      分享
                    </span>
                  )}
                  {m.incognito && (
                    <span
                      className={`inline-block mr-2 px-1.5 py-0.5 rounded-md text-[10px] font-medium align-middle ${
                        m.sender === "user"
                          ? "bg-white/25 text-white"
                          : "bg-twilight-100/90 text-twilight-500"
                      }`}
                    >
                      无痕
                    </span>
                  )}
                  {cleanCQCodes(m.content) || m.content}
                </div>
                {m.sender === "character" && m.memory_cues && m.memory_cues.length > 0 && (
                  <MemoryCuesChip cues={m.memory_cues} />
                )}
                <div className="flex items-center gap-2 mt-1 px-1">
                  <span className="text-[10px] text-twilight-300">
                    {formatMessageTime(
                      m as { created_at?: string | null; timestamp?: string | null },
                    )}
                  </span>
                  {voiceStatus?.enabled && m.sender === "character" && (
                    <button
                      type="button"
                      onClick={() => speech.toggleSpeak(m.id, cleanCQCodes(m.content) || m.content)}
                      title={speech.playingId === m.id ? "停止朗读" : "朗读回复"}
                      className="inline-flex items-center gap-1 text-[10px] text-twilight-400 hover:text-sakura-500 transition-colors"
                    >
                      {speech.loadingId === m.id ? (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      ) : speech.playingId === m.id ? (
                        <Square className="w-3 h-3 text-sakura-500" />
                      ) : (
                        <Volume2 className="w-3 h-3" />
                      )}
                      {speech.playingId === m.id ? "停止" : "朗读"}
                    </button>
                  )}
                </div>
              </div>
            </motion.div>
          ))}
          {optimisticText && (
            <div className="flex gap-3 flex-row-reverse">
              <div className="w-8 h-8 rounded-xl flex items-center justify-center shrink-0 bg-gradient-to-br from-sky-soft-300 to-sky-soft-500 text-white">
                <User className="w-4 h-4" />
              </div>
              <div className="max-w-[75%]">
                <div className="px-4 py-2.5 rounded-2xl text-sm bg-gradient-to-r from-sky-soft-300 to-sky-soft-400 text-white rounded-tr-md opacity-85">
                  {incognitoMode && (
                    <span className="inline-block mr-2 px-1.5 py-0.5 rounded-md text-[10px] font-medium bg-white/25 text-white align-middle">
                      无痕
                    </span>
                  )}
                  {optimisticText}
                </div>
              </div>
            </div>
          )}
          {isSending && streamingContent === null && (
            <div className="flex gap-3">
              <CharacterAvatar
                name={character?.name ?? "居民"}
                avatarUrl={character?.avatar_url}
                themeColor={
                  typeof character?.traits?.favorite_color === "string"
                    ? character.traits.favorite_color
                    : undefined
                }
                occupation={character?.occupation}
                size="sm"
                className="!w-8 !h-8 !rounded-xl shrink-0"
              />
              <div className="max-w-[75%]">
                <div className="px-4 py-2.5 rounded-2xl text-xs leading-relaxed bg-white/80 text-twilight-400 rounded-tl-md border border-sakura-200/50 shadow-sm inline-flex items-center gap-2">
                  <span className="inline-flex gap-1">
                    <span className="w-1.5 h-1.5 rounded-full bg-sakura-400 animate-bounce" />
                    <span className="w-1.5 h-1.5 rounded-full bg-sakura-400 animate-bounce [animation-delay:120ms]" />
                    <span className="w-1.5 h-1.5 rounded-full bg-sakura-400 animate-bounce [animation-delay:240ms]" />
                  </span>
                  <span>
                    {character?.name ?? "对方"}正在
                    {character?.state?.location
                      ? `${describeScene(character.state.location, "小镇")}里`
                      : ""}
                    组织回复…
                  </span>
                </div>
              </div>
            </div>
          )}
          {streamingContent !== null && (
            <div className="flex gap-3">
              <CharacterAvatar
                name={character?.name ?? "居民"}
                avatarUrl={character?.avatar_url}
                themeColor={
                  typeof character?.traits?.favorite_color === "string"
                    ? character.traits.favorite_color
                    : undefined
                }
                occupation={character?.occupation}
                size="sm"
                className="!w-8 !h-8 !rounded-xl shrink-0"
              />
              <div className="max-w-[75%]">
                <div className="px-4 py-2.5 rounded-2xl text-sm leading-relaxed bg-white/80 text-twilight-600 rounded-tl-md border border-sakura-200/60 shadow-sm">
                  {streamingContent || <span className="text-twilight-300">正在输入……</span>}
                  <span className="inline-block w-1.5 h-4 ml-0.5 align-middle bg-sakura-400 animate-pulse rounded-sm" />
                </div>
              </div>
            </div>
          )}
          <div ref={bottomRef} />
        </div>
      </GlassCard>

      {incognitoMode && (
        <div className="mb-2 px-3.5 py-1.5 rounded-xl bg-twilight-50/90 border border-twilight-200/70 text-[11px] text-twilight-600 flex items-center justify-between gap-2">
          <span className="inline-flex items-center gap-1.5">
            <EyeOff className="w-3.5 h-3.5 text-twilight-500 shrink-0" />
            无痕对话已开启：本轮倾诉不会记入 TA 的长期记忆、对话摘要或回忆纪念册
          </span>
          <button
            type="button"
            onClick={() => setIncognitoMode(false)}
            className="text-twilight-400 hover:text-twilight-600 underline shrink-0"
          >
            关闭
          </button>
        </div>
      )}

      <div className="flex gap-3 items-end">
        <button
          type="button"
          onClick={() => setIncognitoMode((prev) => !prev)}
          aria-pressed={incognitoMode}
          aria-label={incognitoMode ? "关闭无痕对话" : "开启本轮无痕对话"}
          title={
            incognitoMode
              ? "无痕模式已开启（点击恢复正常记忆）"
              : "开启本轮无痕对话（不记入 TA 的长期记忆）"
          }
          className={`p-3 rounded-2xl border transition-all shrink-0 ${
            incognitoMode
              ? "bg-twilight-500 text-white border-twilight-500 shadow-sm"
              : "bg-white/70 text-twilight-400 border-white/50 hover:text-twilight-600"
          }`}
        >
          <EyeOff className="w-5 h-5" />
        </button>
        <textarea
          ref={textareaRef}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder={
            voiceInput.listening
              ? "正在聆听语音输入..."
              : incognitoMode
                ? "无痕输入中（本轮不写入长期记忆）..."
                : "输入消息..."
          }
          rows={1}
          className="flex-1 px-4 py-3 rounded-2xl bg-white/70 border border-white/40 text-sm text-twilight-600 placeholder-twilight-300 resize-none max-h-32 overflow-y-auto focus:outline-none focus:border-sakura-300/50 transition-colors"
        />
        {voiceInput.supported && (
          <button
            type="button"
            onClick={voiceInput.toggleListening}
            title={voiceInput.listening ? "停止语音输入" : "语音输入"}
            className={`p-3 rounded-2xl border transition-all ${
              voiceInput.listening
                ? "bg-rose-500 text-white border-rose-500 animate-pulse"
                : "bg-white/70 text-twilight-500 border-white/50 hover:text-sakura-600"
            }`}
          >
            {voiceInput.listening ? <MicOff className="w-5 h-5" /> : <Mic className="w-5 h-5" />}
          </button>
        )}
        {wsPending || streamingContent !== null ? (
          <button
            type="button"
            onClick={handleCancelGeneration}
            title="停止生成"
            aria-label="停止生成"
            className="inline-flex items-center gap-1.5 px-3.5 py-3 rounded-2xl bg-gradient-to-r from-rose-400 to-rose-500 text-white text-xs font-semibold hover:shadow-lg hover:shadow-rose-400/30 transition-all shrink-0"
          >
            <Square className="w-4 h-4 fill-current" />
            <span>停止生成</span>
          </button>
        ) : (
          <button
            onClick={handleSend}
            disabled={!input.trim() || !userId || isSending}
            className="p-3 rounded-2xl bg-gradient-to-r from-sakura-400 to-sakura-500 text-white disabled:opacity-40 disabled:cursor-not-allowed hover:shadow-lg hover:shadow-sakura-400/30 transition-all"
          >
            <Send className="w-5 h-5" />
          </button>
        )}
      </div>
    </div>
  );
}
