import { useEffect, useState } from "react";
import { BellOff, MoonStar, Save, ShieldCheck } from "lucide-react";
import { AnimeButton, GlassCard } from "@/components/ui";
import { useCharacters, useSharePreferences, useUpdateSharePreferences } from "@/lib/queries";
import { toast } from "@/stores/toast";

/**
 * 通知中心「主动分享免打扰、按角色静音与自适应防打扰退避」偏好卡片。
 */
export function SharePreferencesCard() {
  const { data, isLoading, error } = useSharePreferences();
  const { data: charsData } = useCharacters({ active_only: true });
  const updatePrefs = useUpdateSharePreferences();

  const [quietEnabled, setQuietEnabled] = useState(false);
  const [startHour, setStartHour] = useState(23);
  const [endHour, setEndHour] = useState(8);
  const [adaptive, setAdaptive] = useState(true);
  const [mutedIds, setMutedIds] = useState<string[]>([]);
  const [hasEdits, setHasEdits] = useState(false);

  useEffect(() => {
    // 仅在无未保存本地修改时同步远端偏好，防止切窗 refetchOnWindowFocus 冲掉正在编辑的开关
    if (!data || hasEdits) return;
    setQuietEnabled(data.quiet_hours_enabled);
    setStartHour(data.quiet_start_hour);
    setEndHour(data.quiet_end_hour);
    setAdaptive(data.adaptive_backoff_enabled);
    setMutedIds(data.muted_characters ?? []);
  }, [data, hasEdits]);

  const toggleMute = (charId: string) => {
    setHasEdits(true);
    setMutedIds((prev) =>
      prev.includes(charId) ? prev.filter((id) => id !== charId) : [...prev, charId],
    );
  };

  const handleSave = () => {
    updatePrefs.mutate(
      {
        quiet_hours_enabled: quietEnabled,
        quiet_start_hour: startHour,
        quiet_end_hour: endHour,
        muted_characters: mutedIds,
        adaptive_backoff_enabled: adaptive,
      },
      {
        onSuccess: () => {
          setHasEdits(false);
          toast.success("防打扰偏好已保存");
        },
        onError: (err) => toast.error(err instanceof Error ? err.message : "保存失败"),
      },
    );
  };

  const activeChars = charsData?.data ?? [];

  return (
    <GlassCard hover={false} className="space-y-3 border-twilight-200/60">
      <div className="flex items-center justify-between flex-wrap gap-2">
        <div className="flex items-center gap-2 text-sm font-semibold text-twilight-600">
          <MoonStar className="w-4 h-4 text-sakura-500" />
          <span>主动分享防打扰设置</span>
        </div>
        <AnimeButton
          onClick={handleSave}
          disabled={updatePrefs.isPending || isLoading || !data}
          className="!px-3 !py-1.5 !text-xs inline-flex items-center gap-1"
        >
          <Save className="w-3.5 h-3.5" />
          {updatePrefs.isPending ? "保存中..." : isLoading ? "加载中..." : "保存偏好"}
        </AnimeButton>
      </div>

      {error && (
        <div className="px-3 py-2 rounded-xl bg-red-50/80 border border-red-200/70 text-xs text-red-600">
          防打扰偏好加载失败：{error instanceof Error ? error.message : "请稍后重试"}
        </div>
      )}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs text-twilight-600">
        <div className="rounded-xl bg-white/65 border border-white/60 p-3 space-y-2">
          <label className="flex items-center gap-2 font-medium cursor-pointer">
            <input
              type="checkbox"
              checked={quietEnabled}
              onChange={(e) => {
                setHasEdits(true);
                setQuietEnabled(e.target.checked);
              }}
              className="rounded accent-sakura-500"
            />
            <span>启用夜间免打扰时段（Quiet Hours）</span>
          </label>
          <div className="flex items-center gap-2 text-twilight-500 pl-5">
            <span>从</span>
            <select
              value={startHour}
              disabled={!quietEnabled}
              onChange={(e) => {
                setHasEdits(true);
                setStartHour(Number(e.target.value));
              }}
              className="px-2 py-1 rounded-lg bg-white border border-white/70"
            >
              {Array.from({ length: 24 }, (_, h) => (
                <option key={h} value={h}>
                  {String(h).padStart(2, "0")}:00
                </option>
              ))}
            </select>
            <span>至</span>
            <select
              value={endHour}
              disabled={!quietEnabled}
              onChange={(e) => {
                setHasEdits(true);
                setEndHour(Number(e.target.value));
              }}
              className="px-2 py-1 rounded-lg bg-white border border-white/70"
            >
              {Array.from({ length: 24 }, (_, h) => (
                <option key={h} value={h}>
                  {String(h).padStart(2, "0")}:00
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="rounded-xl bg-white/65 border border-white/60 p-3 space-y-1.5">
          <label className="flex items-center gap-2 font-medium cursor-pointer">
            <input
              type="checkbox"
              checked={adaptive}
              onChange={(e) => {
                setHasEdits(true);
                setAdaptive(e.target.checked);
              }}
              className="rounded accent-sakura-500"
            />
            <span className="inline-flex items-center gap-1">
              <ShieldCheck className="w-3.5 h-3.5 text-emerald-500" />
              自适应防刷屏退避
            </span>
          </label>
          <p className="text-[11px] text-twilight-400 pl-5 leading-relaxed">
            同一角色连续发出多条主动分享而你未回复时自动暂停推送，你再次开口后立即恢复。
          </p>
        </div>
      </div>

      {activeChars.length > 0 && (
        <div className="rounded-xl bg-white/65 border border-white/60 p-3 space-y-2 text-xs">
          <div className="font-medium text-twilight-600 flex items-center gap-1.5">
            <BellOff className="w-3.5 h-3.5 text-twilight-400" />
            <span>按角色静音主动分享（已静音 {mutedIds.length} 位）</span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {activeChars.map((ch) => {
              const muted = mutedIds.includes(ch.id);
              return (
                <button
                  key={ch.id}
                  type="button"
                  onClick={() => toggleMute(ch.id)}
                  className={`px-2.5 py-1 rounded-full border text-[11px] transition-all ${
                    muted
                      ? "bg-rose-50 text-rose-600 border-rose-200 font-medium"
                      : "bg-white/70 text-twilight-500 border-white/70 hover:border-sakura-200"
                  }`}
                >
                  {muted ? "🔇 " : ""}
                  {ch.name}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </GlassCard>
  );
}
