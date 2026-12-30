import { Link } from "@tanstack/react-router";
import { ArrowLeft, BookOpen, Brain } from "lucide-react";
import { CharacterAvatar } from "@/components/CharacterAvatar";
import { MOOD_EMOJI } from "@/components/map/mapConstants";
import type { ChatSocketStatus } from "@/hooks/useChatSocket";

interface ChatHeaderCharacter {
  name: string;
  avatar_url?: string | null;
  occupation?: string | null;
  traits?: Record<string, unknown> | null;
  state?: { mood?: string | null } | null;
}

interface ChatHeaderBarProps {
  characterId: string;
  character: ChatHeaderCharacter | undefined;
  wsStatus: ChatSocketStatus;
  memoryDrawerOpen: boolean;
  onToggleMemoryDrawer: () => void;
}

export function ChatHeaderBar({
  characterId,
  character,
  wsStatus,
  memoryDrawerOpen,
  onToggleMemoryDrawer,
}: ChatHeaderBarProps) {
  return (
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
        onClick={onToggleMemoryDrawer}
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
  );
}
