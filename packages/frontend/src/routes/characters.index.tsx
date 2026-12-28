import { createFileRoute, Link } from "@tanstack/react-router";
import { motion, AnimatePresence } from "framer-motion";
import { useMemo, useState } from "react";
import { Trash2, AlertTriangle, Search, MessageCircle, Clock, MapPin } from "lucide-react";
import {
  ErrorDisplay,
  StatusBadge,
  PageHeader,
  SkeletonList,
  EmptyState,
  GlassCard,
  AnimeButton,
} from "@/components/ui";
import { CharacterAvatar } from "@/components/CharacterAvatar";
import { MOOD_EMOJI } from "@/components/map/mapConstants";
import { describeMood, describeScene } from "@/lib/companionStatus";
import { formatRelativeTime } from "@/lib/format";
import { useCharacters, useConversations, useDeleteCharacter } from "@/lib/queries";
import { useAuthStore } from "@/stores/auth";
import { useEffectiveViewMode } from "@/stores/viewMode";

export const Route = createFileRoute("/characters/")({
  component: CharactersListPage,
});

const container = {
  hidden: { opacity: 0 },
  show: {
    opacity: 1,
    transition: { staggerChildren: 0.06 },
  },
};

const cardItem = {
  hidden: { opacity: 0, y: 20 },
  show: { opacity: 1, y: 0 },
};

function CharactersListPage() {
  const role = useAuthStore((s) => s.role);
  const isDirectorView = useEffectiveViewMode() === "director";
  const canDeleteCharacter = role === "admin";
  const { data, isLoading, error } = useCharacters();
  const { data: conversationsData } = useConversations(100);
  const deleteCharacter = useDeleteCharacter();
  const [searchQuery, setSearchQuery] = useState("");
  const [listFilter, setListFilter] = useState<"all" | "chatted">("all");
  const [pendingDelete, setPendingDelete] = useState<{
    id: string;
    name: string;
  } | null>(null);

  // 记录当前用户与每位居民的最近聊天时间（用毫秒时间戳排序，避免 ISO 字符串微秒/时区字典序错位）
  const lastChatByCharacter = useMemo(() => {
    const map = new Map<string, { iso: string; ms: number }>();
    for (const conv of conversationsData?.data ?? []) {
      const ts = conv.last_message_at || conv.created_at;
      if (!ts) continue;
      const ms = Date.parse(ts);
      if (Number.isNaN(ms)) continue;
      const prev = map.get(conv.character_id);
      if (!prev || ms > prev.ms) {
        map.set(conv.character_id, { iso: ts, ms });
      }
    }
    return map;
  }, [conversationsData?.data]);

  const queryLower = searchQuery.trim().toLowerCase();
  const filteredCharacters = useMemo(() => {
    const list = (data?.data ?? []).filter((char) => {
      if (listFilter === "chatted" && !lastChatByCharacter.has(char.id)) {
        return false;
      }
      if (!queryLower) return true;
      const personality = Array.isArray(char.traits?.personality)
        ? (char.traits.personality as string[]).join(" ")
        : "";
      const sceneLabel = char.location ? describeScene(char.location, char.location) : "";
      return (
        char.name.toLowerCase().includes(queryLower) ||
        (char.occupation ?? "").toLowerCase().includes(queryLower) ||
        (char.backstory ?? "").toLowerCase().includes(queryLower) ||
        sceneLabel.toLowerCase().includes(queryLower) ||
        (char.location ?? "").toLowerCase().includes(queryLower) ||
        personality.toLowerCase().includes(queryLower)
      );
    });
    return [...list].sort((a, b) => {
      const msA = lastChatByCharacter.get(a.id)?.ms ?? -1;
      const msB = lastChatByCharacter.get(b.id)?.ms ?? -1;
      if (msA !== msB) return msB - msA;
      if (a.is_active !== b.is_active) return a.is_active ? -1 : 1;
      return a.name.localeCompare(b.name, "zh-CN");
    });
  }, [data?.data, lastChatByCharacter, listFilter, queryLower]);

  const handleConfirmDelete = () => {
    if (!pendingDelete) return;
    deleteCharacter.mutate(pendingDelete.id, {
      onSuccess: () => {
        setPendingDelete(null);
      },
      onError: () => {
        // 错误信息由 mutation 内部抛出，保留对话框让用户看到错误
      },
    });
  };

  return (
    <div className="space-y-6 animate-fade-in-up">
      <div className="flex items-start justify-between flex-wrap gap-3">
        <PageHeader title="角色列表" subtitle="小镇中的所有角色" icon="👥" />
        <div className="flex items-center gap-2 pt-1 flex-wrap">
          <div className="inline-flex rounded-xl bg-white/65 border border-white/60 p-0.5 text-xs">
            <button
              type="button"
              onClick={() => setListFilter("all")}
              className={`px-2.5 py-1 rounded-lg transition-colors ${
                listFilter === "all"
                  ? "bg-sakura-400 text-white font-medium shadow-sm"
                  : "text-twilight-500 hover:text-sakura-600"
              }`}
            >
              全部居民 ({data?.data.length ?? 0})
            </button>
            <button
              type="button"
              onClick={() => setListFilter("chatted")}
              className={`px-2.5 py-1 rounded-lg transition-colors ${
                listFilter === "chatted"
                  ? "bg-sakura-400 text-white font-medium shadow-sm"
                  : "text-twilight-500 hover:text-sakura-600"
              }`}
            >
              已结识 ({lastChatByCharacter.size})
            </button>
          </div>
          <div className="relative">
            <Search className="w-4 h-4 text-twilight-400 absolute left-3 top-1/2 -translate-y-1/2" />
            <input
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="搜索姓名、职业、性格或场景..."
              className="pl-9 pr-3 py-1.5 rounded-xl bg-white/70 border border-white/60 text-xs text-twilight-600 placeholder-twilight-300 focus:outline-none focus:border-sakura-300 w-52"
            />
          </div>
          {isDirectorView && (
            <>
              {canDeleteCharacter && (
                <Link
                  to="/import"
                  className="px-3 py-1.5 rounded-xl bg-white/65 border border-sakura-200/60 text-xs font-medium text-twilight-600 hover:bg-sakura-50 hover:text-sakura-600 transition-colors"
                >
                  📥 导入角色卡
                </Link>
              )}
              <Link
                to="/export"
                className="px-3 py-1.5 rounded-xl bg-white/65 border border-sakura-200/60 text-xs font-medium text-twilight-600 hover:bg-sakura-50 hover:text-sakura-600 transition-colors"
              >
                📦 导出记录
              </Link>
            </>
          )}
        </div>
      </div>

      {isLoading && <SkeletonList count={4} />}
      {error && <ErrorDisplay error={error} />}
      {data && data.data.length === 0 && (
        <EmptyState icon="👻" title="还没有角色" subtitle="导入角色卡后将显示在这里" />
      )}
      {data && data.data.length > 0 && filteredCharacters.length === 0 && (
        <EmptyState
          icon="🔍"
          title={listFilter === "chatted" && !searchQuery ? "还没有结识的居民" : "未找到匹配的居民"}
          subtitle={
            listFilter === "chatted" && !searchQuery
              ? "切回「全部居民」挑一位感兴趣的朋友打声招呼吧"
              : `没有找到与「${searchQuery}」相关的居民，换个关键词试试吧`
          }
        />
      )}

      {filteredCharacters.length > 0 && (
        <motion.div
          variants={container}
          initial="hidden"
          animate="show"
          className="grid md:grid-cols-2 gap-4"
        >
          {filteredCharacters.map((char) => (
            <motion.div key={char.id} variants={cardItem}>
              <GlassCard className="!p-0 group" hover>
                <div className="p-5 flex items-center gap-4">
                  <Link
                    to="/characters/$characterId"
                    params={{ characterId: char.id }}
                    className="flex items-center gap-4 flex-1 min-w-0"
                  >
                    <CharacterAvatar
                      name={char.name}
                      avatarUrl={char.avatar_url}
                      themeColor={
                        typeof char.traits?.favorite_color === "string"
                          ? char.traits.favorite_color
                          : undefined
                      }
                      occupation={char.occupation}
                      moodEmoji={char.mood ? (MOOD_EMOJI[char.mood] ?? null) : null}
                      size="md"
                      className="group-hover:scale-105 transition-transform shrink-0"
                    />
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center gap-2 mb-1 flex-wrap">
                        <span className="font-semibold text-sakura-600 text-lg truncate">
                          {char.name}
                        </span>
                        <StatusBadge
                          status={char.is_active ? "ok" : "idle"}
                          label={char.is_active ? "活跃" : "休眠"}
                        />
                        {lastChatByCharacter.has(char.id) && (
                          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium bg-sky-soft-50 text-sky-soft-600 border border-sky-soft-200/70">
                            <Clock className="w-2.5 h-2.5" />
                            最近聊过 · {formatRelativeTime(lastChatByCharacter.get(char.id)?.iso)}
                          </span>
                        )}
                      </div>
                      <div className="text-sm text-twilight-400 flex items-center gap-2 flex-wrap">
                        <span>
                          {char.age ? `${char.age}岁 · ` : ""}
                          {char.occupation ?? "未知职业"}
                        </span>
                        {char.location && (
                          <span className="inline-flex items-center gap-0.5 px-2 py-0.5 rounded-full text-[11px] bg-sakura-50/75 text-sakura-600 border border-sakura-200/50">
                            <MapPin className="w-3 h-3 shrink-0" />
                            {describeScene(char.location, char.location)}
                          </span>
                        )}
                        {char.mood && (
                          <span className="text-xs text-twilight-400">
                            {MOOD_EMOJI[char.mood] ?? "😌"} {describeMood(char.mood)}
                          </span>
                        )}
                      </div>
                      {char.backstory && (
                        <div className="text-xs text-twilight-300 mt-1 line-clamp-1">
                          {char.backstory}
                        </div>
                      )}
                    </div>
                  </Link>
                  <div className="flex items-center gap-2 shrink-0">
                    <Link
                      to="/chat/$characterId"
                      params={{ characterId: char.id }}
                      title={`与 ${char.name} 对话`}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-xl bg-sakura-50/90 text-sakura-600 border border-sakura-200/70 hover:bg-sakura-400 hover:text-white text-xs font-medium transition-colors shrink-0"
                    >
                      <MessageCircle className="w-3.5 h-3.5" />
                      <span className="hidden sm:inline">聊天</span>
                    </Link>
                    {canDeleteCharacter && (
                      <motion.button
                        whileHover={{ scale: 1.12 }}
                        whileTap={{ scale: 0.9 }}
                        onClick={() => setPendingDelete({ id: char.id, name: char.name })}
                        title="删除角色"
                        className="w-9 h-9 rounded-xl flex items-center justify-center text-twilight-400 hover:bg-red-50 hover:text-red-500 transition-colors shrink-0"
                      >
                        <Trash2 className="w-4 h-4" />
                      </motion.button>
                    )}
                    <Link
                      to="/characters/$characterId"
                      params={{ characterId: char.id }}
                      aria-label={`查看 ${char.name} 档案`}
                      className="w-8 h-8 rounded-full bg-white/50 flex items-center justify-center text-sakura-400 group-hover:bg-sakura-400 group-hover:text-white transition-colors"
                    >
                      →
                    </Link>
                  </div>
                </div>
              </GlassCard>
            </motion.div>
          ))}
        </motion.div>
      )}

      {/* 删除确认对话框 */}
      <AnimatePresence>
        {pendingDelete && (
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 backdrop-blur-sm p-4"
            onClick={() => !deleteCharacter.isPending && setPendingDelete(null)}
          >
            <motion.div
              initial={{ scale: 0.9, y: 20, opacity: 0 }}
              animate={{ scale: 1, y: 0, opacity: 1 }}
              exit={{ scale: 0.9, y: 20, opacity: 0 }}
              transition={{ type: "spring", stiffness: 300, damping: 24 }}
              onClick={(e) => e.stopPropagation()}
              className="w-full max-w-md"
            >
              <GlassCard hover={false}>
                <div className="flex items-start gap-3 mb-4">
                  <div className="w-11 h-11 rounded-2xl bg-gradient-to-br from-red-300 to-red-500 flex items-center justify-center text-white shrink-0 shadow-md">
                    <AlertTriangle className="w-5 h-5" />
                  </div>
                  <div>
                    <h3 className="font-semibold text-red-600 text-lg">确认删除角色</h3>
                    <p className="text-sm text-twilight-400 mt-1">
                      此操作不可恢复，角色的所有数据将被永久删除
                    </p>
                  </div>
                </div>

                <div className="p-3 rounded-xl bg-red-50/60 border border-red-200/40 mb-5">
                  <div className="text-sm text-twilight-500">
                    即将删除角色：
                    <span className="font-semibold text-red-600">{pendingDelete.name}</span>
                  </div>
                  <div className="text-xs text-twilight-400 mt-1">
                    包括：状态、行为记录、记忆、反思、计划、对话、关系、日记
                  </div>
                </div>

                {deleteCharacter.isError && (
                  <div className="mb-4 p-3 rounded-xl bg-red-50/80 border border-red-200/50 text-sm text-red-600">
                    {deleteCharacter.error.message}
                  </div>
                )}

                <div className="flex items-center justify-end gap-2">
                  <AnimeButton
                    variant="secondary"
                    onClick={() => setPendingDelete(null)}
                    disabled={deleteCharacter.isPending}
                    className="!px-4 !py-2 !text-sm"
                  >
                    取消
                  </AnimeButton>
                  <AnimeButton
                    variant="danger"
                    onClick={handleConfirmDelete}
                    disabled={deleteCharacter.isPending}
                    className="!px-4 !py-2 !text-sm"
                  >
                    <span className="flex items-center gap-1.5">
                      <Trash2 className="w-3.5 h-3.5" />
                      {deleteCharacter.isPending ? "删除中..." : "确认删除"}
                    </span>
                  </AnimeButton>
                </div>
              </GlassCard>
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}
