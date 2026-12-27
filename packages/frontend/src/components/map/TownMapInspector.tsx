import { Link } from "@tanstack/react-router";
import { ExternalLink, MessageCircle, Navigation, Sparkles } from "lucide-react";
import { CharacterAvatar } from "@/components/CharacterAvatar";
import { GlassCard, ProgressBar, StatusBadge } from "@/components/ui";
import type { MapCharacter, MapScene } from "@/lib/api-types";
import { useAuthStore } from "@/stores/auth";
import { useEffectiveViewMode } from "@/stores/viewMode";
import {
  describeEmotionAtmosphere,
  describeMood,
  describeSatiety,
  describeStamina,
} from "@/lib/companionStatus";
import { MOOD_EMOJI, SCENE_LAYOUT } from "./mapConstants";

interface TownMapInspectorProps {
  scenes: MapScene[];
  scenesById: Map<string, MapScene>;
  selectedScene: MapScene | null;
  selectedCharacter: MapCharacter | null;
  selectedCharId: string | null;
  adjacentMinutes: Map<string, number>;
  moving: boolean;
  onSelectScene: (sceneId: string) => void;
  onSelectCharacter: (characterId: string) => void;
  onQuickMove: (characterId: string, toScene: string) => void;
}

export function TownMapInspector({
  scenes,
  scenesById,
  selectedScene,
  selectedCharacter,
  selectedCharId,
  adjacentMinutes,
  moving,
  onSelectScene,
  onSelectCharacter,
  onQuickMove,
}: TownMapInspectorProps) {
  const canAccessDirector = useAuthStore((s) => s.canAccessDirector);
  const viewMode = useEffectiveViewMode();
  const isDirectorView = viewMode === "director";

  const selectedStamina = selectedCharacter ? describeStamina(selectedCharacter.stamina) : null;
  const selectedSatiety = selectedCharacter ? describeSatiety(selectedCharacter.satiety) : null;
  const selectedAtmosphere = selectedCharacter
    ? describeEmotionAtmosphere(selectedCharacter.mood_valence, selectedCharacter.mood_arousal)
    : null;

  // 若选中场景有近期「活故事气泡」，匹配故事点名角色（或首名在场角色）生成一键带上下文开场白
  const sceneStoryTarget = (() => {
    if (!selectedScene?.recent_story || selectedScene.characters.length === 0) return null;
    const story = selectedScene.recent_story;
    const mentioned = selectedScene.characters.find((c) => story.includes(c.name));
    return mentioned ?? selectedScene.characters[0] ?? null;
  })();
  const sceneStoryStarter = selectedScene?.recent_story
    ? `刚刚在${selectedScene.name}听说「${selectedScene.recent_story}」，具体发生了什么有意思的事呀？`
    : undefined;
  const charSceneStory = selectedCharacter
    ? scenesById.get(selectedCharacter.location)?.recent_story
    : null;
  const charStoryStarter =
    selectedCharacter && charSceneStory
      ? `刚在${scenesById.get(selectedCharacter.location)?.name ?? "小镇"}看到「${charSceneStory}」，能和我讲讲吗？`
      : undefined;

  return (
    <div className="space-y-4">
      {selectedCharacter && (
        <GlassCard hover={false} className="space-y-3 border-sakura-200/80">
          <div className="flex items-center gap-3 min-w-0">
            <CharacterAvatar
              name={selectedCharacter.name}
              occupation={selectedCharacter.occupation}
              moodEmoji={MOOD_EMOJI[selectedCharacter.mood ?? ""] ?? "😌"}
              size="sm"
              className="!w-11 !h-11"
            />
            <div className="min-w-0">
              <div className="font-semibold text-twilight-700 truncate flex items-center gap-1.5">
                {selectedCharacter.name}
                <span>{MOOD_EMOJI[selectedCharacter.mood ?? ""] ?? "😌"}</span>
              </div>
              <div className="text-xs text-twilight-400 truncate">
                {selectedCharacter.occupation ?? "小镇居民"} ·{" "}
                {selectedCharacter.current_action_name ?? "自由活动中"}
              </div>
              {selectedCharacter.mood_valence != null &&
                selectedCharacter.mood_arousal != null &&
                (isDirectorView ? (
                  <div className="text-[11px] text-twilight-400 mt-0.5">
                    心境效价 {selectedCharacter.mood_valence >= 0 ? "+" : ""}
                    {selectedCharacter.mood_valence.toFixed(2)} · 唤醒度{" "}
                    {Math.round(selectedCharacter.mood_arousal * 100)}%
                  </div>
                ) : (
                  selectedAtmosphere && (
                    <div className="text-[11px] text-twilight-400 mt-0.5">
                      此刻心境：{selectedAtmosphere}
                    </div>
                  )
                ))}
            </div>
          </div>

          {isDirectorView ? (
            <div className="grid grid-cols-2 gap-3 text-xs">
              <div>
                <div className="flex justify-between text-twilight-400 mb-1">
                  <span>精力</span>
                  <span>{selectedCharacter.stamina}/100</span>
                </div>
                <ProgressBar value={selectedCharacter.stamina} color="sakura" />
              </div>
              <div>
                <div className="flex justify-between text-twilight-400 mb-1">
                  <span>饱腹度</span>
                  <span>{selectedCharacter.satiety}/100</span>
                </div>
                <ProgressBar value={selectedCharacter.satiety} color="sky" />
              </div>
            </div>
          ) : (
            <div className="flex flex-wrap gap-1.5 text-[11px]">
              <span className="px-2.5 py-1 rounded-xl bg-sakura-50/80 text-sakura-600 border border-sakura-200/60">
                ✨ {selectedStamina?.label ?? "精力不错"}
              </span>
              <span className="px-2.5 py-1 rounded-xl bg-sky-soft-50/80 text-sky-soft-600 border border-sky-soft-200/60">
                🍽️ {selectedSatiety?.label ?? "刚刚好"}
              </span>
              <span className="px-2.5 py-1 rounded-xl bg-white/75 text-twilight-500 border border-white/60">
                {MOOD_EMOJI[selectedCharacter.mood ?? ""] ?? "😌"}{" "}
                {describeMood(selectedCharacter.mood)}
              </span>
            </div>
          )}

          <div className="flex items-center gap-2 pt-1">
            <Link
              to="/chat/$characterId"
              params={{ characterId: selectedCharacter.id }}
              search={charStoryStarter ? { starter: charStoryStarter } : {}}
              className="flex-1 inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-xl text-xs font-medium bg-gradient-to-r from-sakura-400 to-sakura-500 text-white hover:shadow-md transition-all"
            >
              <MessageCircle className="w-3.5 h-3.5" />
              {charStoryStarter ? "顺着近况开聊" : "实时对话"}
            </Link>
            <Link
              to="/characters/$characterId"
              params={{ characterId: selectedCharacter.id }}
              className="inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-xl text-xs font-medium bg-white/70 border border-white/60 text-twilight-600 hover:bg-white transition-all"
            >
              <ExternalLink className="w-3.5 h-3.5" />
              档案
            </Link>
          </div>

          {canAccessDirector && isDirectorView && (
            <div className="pt-2 border-t border-white/40">
              <label className="text-[11px] text-twilight-400 flex items-center gap-1 mb-1.5">
                <Navigation className="w-3 h-3" />
                快速移动至其他场景（导演/运维）
              </label>
              <select
                defaultValue=""
                disabled={moving}
                onChange={(e) => {
                  const target = e.target.value;
                  if (target) onQuickMove(selectedCharacter.id, target);
                  e.target.value = "";
                }}
                className="w-full px-3 py-1.5 rounded-xl bg-white/80 border border-white/60 text-xs text-twilight-600 focus:outline-none"
              >
                <option value="" disabled>
                  选择目标场景...
                </option>
                {scenes
                  .filter((s) => s.id !== selectedCharacter.location)
                  .map((s) => (
                    <option key={s.id} value={s.id}>
                      {SCENE_LAYOUT[s.id]?.emoji ?? "📍"} {s.name}（{s.is_open ? "开放" : "打烊"}）
                    </option>
                  ))}
              </select>
            </div>
          )}
        </GlassCard>
      )}

      {selectedScene && (
        <GlassCard hover={false} className="space-y-3">
          <div className="flex items-start justify-between gap-2">
            <div>
              <h3 className="font-semibold text-sakura-600 text-base flex items-center gap-1.5">
                <span>{SCENE_LAYOUT[selectedScene.id]?.emoji ?? "📍"}</span>
                {selectedScene.name}
              </h3>
              {selectedScene.description && (
                <p className="text-xs text-twilight-400 mt-1">{selectedScene.description}</p>
              )}
            </div>
            <StatusBadge
              status={selectedScene.is_open ? "ok" : "error"}
              label={selectedScene.is_open ? "营业中" : "已打烊"}
            />
          </div>

          <div className="flex flex-wrap gap-1.5 text-[11px] text-twilight-500">
            <span className="px-2 py-0.5 rounded-lg bg-white/70 border border-white/60">
              开放 {selectedScene.open_hours[0] ?? 0}:00 - {selectedScene.open_hours[1] ?? 24}:00
            </span>
            <span className="px-2 py-0.5 rounded-lg bg-white/70 border border-white/60">
              容量 {selectedScene.characters.length}/{selectedScene.capacity}
            </span>
            {selectedScene.workday_only && (
              <span className="px-2 py-0.5 rounded-lg bg-amber-50 text-amber-700 border border-amber-200/60">
                仅工作日
              </span>
            )}
          </div>

          <ProgressBar
            value={selectedScene.crowdedness * 100}
            color={selectedScene.crowdedness > 0.7 ? "twilight" : "sakura"}
          />

          {selectedScene.recent_story && (
            <div className="rounded-2xl bg-sakura-50/75 border border-sakura-200/70 p-3 space-y-2">
              <div className="text-[11px] font-semibold text-sakura-600 flex items-center gap-1">
                <span>💬</span>
                <span>小镇此刻活故事</span>
              </div>
              <p className="text-xs text-twilight-600 leading-relaxed">
                {selectedScene.recent_story}
              </p>
              {sceneStoryTarget && sceneStoryStarter && (
                <Link
                  to="/chat/$characterId"
                  params={{ characterId: sceneStoryTarget.id }}
                  search={{ starter: sceneStoryStarter }}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-[11px] font-semibold bg-white/90 text-sakura-600 border border-sakura-200/80 hover:bg-sakura-400 hover:text-white transition-colors"
                >
                  <MessageCircle className="w-3 h-3" />
                  顺着这件事找 {sceneStoryTarget.name} 聊聊 →
                </Link>
              )}
            </div>
          )}

          <div className="space-y-2 pt-1">
            <div className="text-xs font-medium text-twilight-500 flex items-center gap-1.5">
              <Sparkles className="w-3.5 h-3.5 text-sakura-400" />
              当前在场角色（{selectedScene.characters.length}）
            </div>
            {selectedScene.characters.length === 0 ? (
              <p className="text-xs text-twilight-300 py-2">这里暂时空无一人</p>
            ) : (
              <div className="space-y-1.5 max-h-56 overflow-y-auto pr-1">
                {selectedScene.characters.map((ch) => (
                  <button
                    key={ch.id}
                    type="button"
                    onClick={() => onSelectCharacter(ch.id)}
                    className={`w-full text-left px-3 py-2 rounded-xl border transition-all flex items-center gap-2.5 ${
                      selectedCharId === ch.id
                        ? "bg-sakura-50/90 border-sakura-300"
                        : "bg-white/60 border-white/50 hover:bg-white/85"
                    }`}
                  >
                    <CharacterAvatar
                      name={ch.name}
                      occupation={ch.occupation}
                      moodEmoji={MOOD_EMOJI[ch.mood ?? ""] ?? null}
                      size="sm"
                      className="!w-8 !h-8 !rounded-lg"
                    />
                    <div className="min-w-0 flex-1">
                      <div className="text-xs font-medium text-twilight-700 truncate">
                        {ch.name} {MOOD_EMOJI[ch.mood ?? ""] ?? ""}
                      </div>
                      <div className="text-[11px] text-twilight-400 truncate">
                        {ch.current_action_name ?? "休息或自由活动"}
                      </div>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </div>

          {adjacentMinutes.size > 0 && (
            <div className="pt-2 border-t border-white/40">
              <div className="text-[11px] text-twilight-400 mb-1.5">周边直达耗时（虚拟分钟）</div>
              <div className="flex flex-wrap gap-1.5">
                {Array.from(adjacentMinutes.entries())
                  .sort((a, b) => a[1] - b[1])
                  .slice(0, 6)
                  .map(([targetId, mins]) => (
                    <button
                      key={targetId}
                      type="button"
                      onClick={() => onSelectScene(targetId)}
                      className="px-2 py-1 rounded-lg text-[11px] bg-white/70 hover:bg-sakura-50 border border-white/60 text-twilight-600 transition-colors"
                    >
                      {SCENE_LAYOUT[targetId]?.emoji ?? "📍"}{" "}
                      {scenesById.get(targetId)?.name ?? targetId}{" "}
                      <span className="text-sakura-500 font-medium">{mins}m</span>
                    </button>
                  ))}
              </div>
            </div>
          )}
        </GlassCard>
      )}
    </div>
  );
}
