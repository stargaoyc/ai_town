import { Link } from "@tanstack/react-router";
import { MapPin, MessageCircle, Sparkles } from "lucide-react";
import { GlassCard } from "@/components/ui";
import { CharacterAvatar } from "@/components/CharacterAvatar";
import { MOOD_EMOJI } from "@/components/map/mapConstants";
import { useRecommendedCharacters } from "@/lib/queries";

export function RecommendedCharactersCard() {
  const { data, isLoading } = useRecommendedCharacters(4);
  const items = data?.data ?? [];
  if (isLoading || items.length === 0) return null;

  return (
    <GlassCard hover={false} className="space-y-3 border-sky-soft-200/60">
      <div className="flex items-center justify-between flex-wrap gap-2">
        <div className="flex items-center gap-2">
          <Sparkles className="w-4 h-4 text-sakura-500" />
          <div>
            <h3 className="text-sm font-bold text-twilight-700">今日初见推荐</h3>
            <p className="text-[11px] text-twilight-400">
              从 3–4 位性格互补、此刻正在小镇活跃的居民开始建立第一段羁绊
            </p>
          </div>
        </div>
        <Link to="/characters" className="text-xs text-sakura-500 hover:underline font-medium">
          浏览全部居民 →
        </Link>
      </div>

      <div className="grid sm:grid-cols-2 lg:grid-cols-4 gap-3">
        {items.map((ch) => (
          <Link
            key={ch.id}
            to="/chat/$characterId"
            params={{ characterId: ch.id }}
            className="group block p-3.5 rounded-2xl bg-white/75 border border-white/70 hover:border-sakura-300/80 hover:bg-white/95 hover:shadow-soft transition-all space-y-2.5"
          >
            <div className="flex items-center gap-3">
              <CharacterAvatar
                name={ch.name}
                avatarUrl={ch.avatar_url}
                themeColor={ch.theme_color}
                occupation={ch.occupation}
                moodEmoji={MOOD_EMOJI[ch.mood] ?? null}
                size="sm"
              />
              <div className="min-w-0 flex-1">
                <div className="font-semibold text-sm text-twilight-700 group-hover:text-sakura-600 truncate">
                  {ch.name}
                </div>
                <div className="text-[11px] text-twilight-400 truncate">
                  {ch.occupation ?? "小镇居民"}
                </div>
              </div>
              {ch.referred_by ? (
                <span className="px-1.5 py-0.5 rounded-full text-[10px] font-medium bg-amber-100/90 text-amber-700 shrink-0">
                  🤝 {ch.referred_by}引荐
                </span>
              ) : (
                !ch.has_chatted && (
                  <span className="px-1.5 py-0.5 rounded-full text-[10px] font-medium bg-sakura-100/90 text-sakura-600 shrink-0">
                    初见
                  </span>
                )
              )}
            </div>

            {ch.personality.length > 0 && (
              <div className="flex flex-wrap gap-1">
                {ch.personality.slice(0, 3).map((tag) => (
                  <span
                    key={tag}
                    className="px-2 py-0.5 rounded-full text-[10px] bg-twilight-50 text-twilight-500 border border-twilight-100/80"
                  >
                    {tag}
                  </span>
                ))}
              </div>
            )}

            <p className="text-[11px] text-twilight-500 line-clamp-2 leading-relaxed">
              {ch.reason}
            </p>

            <div className="flex items-center justify-between text-[11px] pt-1 border-t border-white/60">
              <span className="inline-flex items-center gap-1 text-twilight-400 truncate">
                <MapPin className="w-3 h-3 text-sakura-400 shrink-0" />
                {ch.location_name}
              </span>
              <span className="inline-flex items-center gap-1 text-sakura-500 font-medium shrink-0">
                <MessageCircle className="w-3 h-3" />
                打招呼
              </span>
            </div>
          </Link>
        ))}
      </div>
    </GlassCard>
  );
}
