import { useState } from "react";
import { BookOpen, Brain, ClipboardList, HeartHandshake, Sparkles, TrendingUp } from "lucide-react";
import { EmptyState, GlassCard, ProgressBar } from "@/components/ui";
import {
  describeMood,
  describeRelationCloseness,
  describeSatiety,
  describeScene,
  describeStamina,
} from "@/lib/companionStatus";
import {
  useDiaries,
  useMemories,
  usePlans,
  useReflections,
  useRelations,
  useStateHistory,
} from "@/lib/queries";
import { useEffectiveViewMode } from "@/stores/viewMode";

type ArchiveTab = "memories" | "plans" | "reflections" | "diaries" | "relations" | "history";

const TABS: Array<{ id: ArchiveTab; label: string; icon: typeof Brain }> = [
  { id: "memories", label: "记忆", icon: Brain },
  { id: "plans", label: "计划", icon: ClipboardList },
  { id: "reflections", label: "反思", icon: Sparkles },
  { id: "diaries", label: "日记", icon: BookOpen },
  { id: "relations", label: "关系", icon: HeartHandshake },
  { id: "history", label: "状态趋势", icon: TrendingUp },
];

export function CharacterArchiveTabs({ characterId }: { characterId: string }) {
  const [tab, setTab] = useState<ArchiveTab>("memories");
  const isDirectorView = useEffectiveViewMode() === "director";

  const memories = useMemories(characterId, 20);
  const plans = usePlans(characterId);
  const reflections = useReflections(characterId);
  const diaries = useDiaries(characterId, { limit: 10 });
  const relations = useRelations(characterId);
  const history = useStateHistory(characterId, 20);

  return (
    <GlassCard hover={false} className="space-y-4">
      <div className="flex items-center justify-between flex-wrap gap-2">
        <h3 className="font-semibold text-sakura-600 flex items-center gap-2 text-lg">
          <Brain className="w-5 h-5" />
          角色成长档案
        </h3>
        <div className="flex flex-wrap gap-1 p-1 rounded-xl bg-white/50 border border-white/60">
          {TABS.map((t) => {
            const Icon = t.icon;
            const active = tab === t.id;
            return (
              <button
                key={t.id}
                type="button"
                onClick={() => setTab(t.id)}
                className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-medium transition-all ${
                  active
                    ? "bg-sakura-100 text-sakura-700 shadow-sm"
                    : "text-twilight-400 hover:bg-white/70 hover:text-twilight-600"
                }`}
              >
                <Icon className="w-3.5 h-3.5" />
                {t.label}
              </button>
            );
          })}
        </div>
      </div>

      {tab === "memories" && (
        <div className="space-y-2.5 max-h-96 overflow-y-auto pr-1">
          {(memories.data?.data?.length ?? 0) === 0 && <EmptyState icon="💭" title="暂无记忆" />}
          {memories.data?.data?.map((mem) => (
            <div
              key={mem.id}
              className="p-3 rounded-xl bg-white/40 border border-white/30 hover:bg-white/60 transition-colors"
            >
              <div className="flex items-center justify-between mb-1">
                <span className="text-xs text-twilight-400">
                  {new Date(mem.timestamp).toLocaleString("zh-CN")}
                </span>
                <span className="text-xs text-sakura-500 font-semibold">⭐ {mem.importance}</span>
              </div>
              <p className="text-sm text-twilight-600">{mem.content}</p>
            </div>
          ))}
        </div>
      )}

      {tab === "plans" && (
        <div className="space-y-2.5 max-h-96 overflow-y-auto pr-1">
          {(plans.data?.data?.length ?? 0) === 0 && <EmptyState icon="📋" title="暂无进行中计划" />}
          {plans.data?.data?.map((p) => (
            <div
              key={p.id}
              className="p-3 rounded-xl bg-white/40 border border-white/30 space-y-1.5"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-medium text-twilight-700">{p.title}</span>
                <span className="text-xs px-2 py-0.5 rounded-full bg-sakura-50 text-sakura-600">
                  {p.type} · {p.progress}%
                </span>
              </div>
              {p.description && <p className="text-xs text-twilight-400">{p.description}</p>}
              <ProgressBar value={p.progress} color="sakura" />
            </div>
          ))}
        </div>
      )}

      {tab === "reflections" && (
        <div className="space-y-2.5 max-h-96 overflow-y-auto pr-1">
          {(reflections.data?.data?.length ?? 0) === 0 && (
            <EmptyState icon="✨" title="暂无反思记录" />
          )}
          {reflections.data?.data?.map((r) => (
            <div key={r.id} className="p-3 rounded-xl bg-white/40 border border-white/30">
              <div className="text-xs text-twilight-400 mb-1">
                {new Date(r.created_at).toLocaleString("zh-CN")}
              </div>
              <p className="text-sm text-twilight-600 leading-relaxed">{r.content}</p>
            </div>
          ))}
        </div>
      )}

      {tab === "diaries" && (
        <div className="space-y-2.5 max-h-96 overflow-y-auto pr-1">
          {(diaries.data?.data?.length ?? 0) === 0 && <EmptyState icon="📖" title="暂无日记" />}
          {diaries.data?.data?.map((d) => (
            <div key={d.id} className="p-3 rounded-xl bg-white/40 border border-white/30 space-y-1">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-semibold text-twilight-700">
                  {d.title || "小镇随笔"}
                </span>
                <span className="text-xs text-twilight-400">
                  {d.period} · {d.diary_date?.slice(0, 10)}
                </span>
              </div>
              <p className="text-xs text-twilight-500 leading-relaxed whitespace-pre-line">
                {d.content}
              </p>
            </div>
          ))}
        </div>
      )}

      {tab === "relations" && (
        <div className="grid sm:grid-cols-2 gap-2.5 max-h-96 overflow-y-auto pr-1">
          {(relations.data?.data?.length ?? 0) === 0 && (
            <EmptyState icon="🔗" title="暂无社交关系" />
          )}
          {relations.data?.data?.map((rel) => (
            <div
              key={rel.target_id}
              className="p-3 rounded-xl bg-white/40 border border-white/30 space-y-1.5"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-semibold text-twilight-700">
                  {rel.target_name ?? rel.target_id.slice(0, 8)}
                </span>
                <span className="text-xs px-2 py-0.5 rounded-full bg-sakura-50 text-sakura-600">
                  {isDirectorView
                    ? `${rel.relationship_type} (${rel.strength})`
                    : describeRelationCloseness(rel.relationship_type, rel.strength)}
                </span>
              </div>
              {isDirectorView && <ProgressBar value={rel.strength ?? 0} color="sakura" />}
              {rel.notes && <p className="text-xs text-twilight-400">{rel.notes}</p>}
            </div>
          ))}
        </div>
      )}

      {tab === "history" && (
        <div className="space-y-2 max-h-96 overflow-y-auto pr-1">
          {(history.data?.data?.length ?? 0) === 0 && <EmptyState icon="📈" title="暂无状态历史" />}
          {[...(history.data?.data ?? [])].reverse().map((h, idx) => (
            <div
              key={`${h.updated_at ?? idx}-${idx}`}
              className="p-2.5 rounded-xl bg-white/40 border border-white/30 flex items-center justify-between flex-wrap gap-2 text-xs text-twilight-600"
            >
              <span className="text-twilight-400">
                {h.updated_at ? new Date(h.updated_at).toLocaleString("zh-CN") : "—"}
              </span>
              <span>
                📍 {isDirectorView ? (h.location ?? "未知") : describeScene(h.location, "未知")}
              </span>
              {isDirectorView ? (
                <>
                  <span>⚡ 体力 {h.stamina}</span>
                  <span>🍽️ 饱腹 {h.satiety}</span>
                  <span>😊 {h.mood ?? "calm"}</span>
                </>
              ) : (
                <>
                  <span>✨ {describeStamina(h.stamina).label}</span>
                  <span>🍽️ {describeSatiety(h.satiety).label}</span>
                  <span>😊 {describeMood(h.mood)}</span>
                </>
              )}
              {h.action_id && (
                <span className="px-2 py-0.5 rounded-md bg-white/70 text-sakura-600">
                  {h.action_id}
                </span>
              )}
            </div>
          ))}
        </div>
      )}
    </GlassCard>
  );
}
