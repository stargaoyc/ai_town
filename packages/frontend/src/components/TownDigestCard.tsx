import { Link } from "@tanstack/react-router";
import { BookOpen, Gift, Megaphone, MessageSquareHeart, Newspaper, Sparkles } from "lucide-react";
import { GlassCard } from "@/components/ui";
import { describeScene } from "@/lib/companionStatus";
import { useTownDigest } from "@/lib/queries";
import { DEFAULT_WEATHER_META, WEATHER_LABELS } from "@/components/map/mapConstants";

const DEFAULT_KIND_META = {
  icon: Sparkles,
  badge: "热闻",
  tone: "bg-amber-50/90 text-amber-700 border-amber-200/60",
};

const KIND_META: Record<string, { icon: typeof Sparkles; badge: string; tone: string }> = {
  event: DEFAULT_KIND_META,
  bulletin: {
    icon: Megaphone,
    badge: "公告",
    tone: "bg-sky-soft-50/90 text-sky-soft-700 border-sky-soft-200/60",
  },
  interaction: {
    icon: MessageSquareHeart,
    badge: "互动",
    tone: "bg-sakura-50/90 text-sakura-600 border-sakura-200/60",
  },
  gift: {
    icon: Gift,
    badge: "礼物",
    tone: "bg-rose-50/90 text-rose-600 border-rose-200/60",
  },
  diary: {
    icon: BookOpen,
    badge: "日记",
    tone: "bg-twilight-50/90 text-twilight-600 border-twilight-200/60",
  },
};

export function TownDigestCard() {
  const { data, isLoading } = useTownDigest(24);
  if (isLoading || !data) return null;

  const weatherMeta = WEATHER_LABELS[data.weather] ?? DEFAULT_WEATHER_META;
  const hasHighlights = data.highlights.length > 0;

  return (
    <GlassCard
      hover={false}
      className="space-y-3 border-sakura-200/60 bg-gradient-to-r from-white/85 via-sakura-50/35 to-sky-soft-50/40"
    >
      <div className="flex items-center justify-between flex-wrap gap-2">
        <div className="flex items-center gap-2">
          <span className="w-8 h-8 rounded-xl bg-gradient-to-br from-sakura-400 to-twilight-400 text-white flex items-center justify-center shadow-sm">
            <Newspaper className="w-4 h-4" />
          </span>
          <div>
            <h3 className="text-sm font-bold text-twilight-700">今日小镇速报</h3>
            <p className="text-[11px] text-twilight-400">
              {weatherMeta.emoji} {weatherMeta.label}
              {data.world_time ? ` · ${data.world_time.replace("T", " ").slice(0, 16)}` : ""}
              {data.recent_interactions_count > 0
                ? ` · 近 24h 居民互动 ${data.recent_interactions_count} 次`
                : ""}
            </p>
          </div>
        </div>
        <Link to="/map" className="text-xs text-sakura-500 hover:underline font-medium">
          去 2D 小镇看看 →
        </Link>
      </div>

      {hasHighlights ? (
        <div className="grid md:grid-cols-2 lg:grid-cols-3 gap-2.5">
          {data.highlights.slice(0, 6).map((item, idx) => {
            const meta = KIND_META[item.kind] ?? DEFAULT_KIND_META;
            const Icon = meta.icon;
            const content = (
              <div className="h-full p-3 rounded-2xl bg-white/75 border border-white/70 hover:border-sakura-200/80 hover:bg-white/95 transition-all space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span
                    className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium border ${meta.tone}`}
                  >
                    <Icon className="w-3 h-3" />
                    {meta.badge}
                  </span>
                  {item.scene && (
                    <span className="text-[10px] text-twilight-400 truncate">
                      📍 {describeScene(item.scene, item.scene)}
                    </span>
                  )}
                </div>
                <div className="text-xs font-semibold text-twilight-700 line-clamp-1">
                  {item.title}
                </div>
                <p className="text-[11px] text-twilight-500 line-clamp-2 leading-relaxed">
                  {item.summary}
                </p>
              </div>
            );

            if (item.character_id) {
              const starter =
                item.kind === "diary"
                  ? `刚刚看到你写的「${item.title.replace(/^.+?的日记：/, "")}」，最近心情怎么样呀？`
                  : item.kind === "gift"
                    ? `听说你收到远方礼物啦，拆开的时候开心吗？`
                    : `听说「${item.title}」，具体发生了什么有意思的事呀？`;
              return (
                <Link
                  key={`${item.kind}-${idx}`}
                  to="/chat/$characterId"
                  params={{ characterId: item.character_id }}
                  search={{ starter }}
                  className="block"
                >
                  {content}
                </Link>
              );
            }
            return (
              <Link key={`${item.kind}-${idx}`} to="/map" className="block">
                {content}
              </Link>
            );
          })}
        </div>
      ) : (
        <p className="text-xs text-twilight-400 py-1">
          小镇此刻安静祥和，去 2D 地图逛逛或贴一张广场公告，看看居民们会聊些什么吧。
        </p>
      )}
    </GlassCard>
  );
}
