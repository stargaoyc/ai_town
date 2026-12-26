import { GlassCard } from "@/components/ui";
import type { MapEdge, MapScene, TownMapData } from "@/lib/api-types";
import { avatarColor, MOOD_EMOJI, phaseCanvasBg, SCENE_LAYOUT } from "./mapConstants";

interface TownMapCanvasProps {
  world: TownMapData["world"];
  scenes: MapScene[];
  visibleEdges: MapEdge[];
  zoom: number;
  selectedSceneId: string | null;
  selectedCharId: string | null;
  activeFocusSceneId: string | null;
  matchedSceneIds: Set<string> | null;
  onHoverScene: (sceneId: string | null) => void;
  onSelectScene: (sceneId: string) => void;
  onSelectCharacter: (sceneId: string, characterId: string) => void;
}

const NIGHT_STARS: readonly (readonly [number, number])[] = [
  [90, 40],
  [230, 35],
  [510, 42],
  [760, 50],
  [920, 48],
  [615, 72],
];

const RAIN_DROPS_X: readonly number[] = [120, 260, 420, 580, 740, 880];

export function TownMapCanvas({
  world,
  scenes,
  visibleEdges,
  zoom,
  selectedSceneId,
  selectedCharId,
  activeFocusSceneId,
  matchedSceneIds,
  onHoverScene,
  onSelectScene,
  onSelectCharacter,
}: TownMapCanvasProps) {
  const isNight = world.day_phase === "night";
  const isRainy = world.weather === "rainy" || world.weather === "stormy";

  return (
    <GlassCard hover={false} className="!p-3 overflow-hidden">
      <div
        className={`relative w-full overflow-auto rounded-2xl bg-gradient-to-br ${phaseCanvasBg(
          world.day_phase,
        )} border border-white/50`}
      >
        <svg
          viewBox="0 0 1000 640"
          className="h-auto select-none transition-all duration-200 block"
          style={{
            width: `${Math.round(zoom * 100)}%`,
            minWidth: `${Math.round(680 * zoom)}px`,
          }}
        >
          <defs>
            <radialGradient id="town-sun" cx="85%" cy="12%" r="35%">
              <stop offset="0%" stopColor={isNight ? "#93c5fd" : "#fde68a"} stopOpacity="0.45" />
              <stop offset="100%" stopColor={isNight ? "#1e293b" : "#ffffff"} stopOpacity="0" />
            </radialGradient>
            <linearGradient id="coast-water" x1="0%" y1="0%" x2="100%" y2="100%">
              <stop offset="0%" stopColor="#38bdf8" stopOpacity="0.32" />
              <stop offset="100%" stopColor="#0284c7" stopOpacity="0.48" />
            </linearGradient>
          </defs>

          <rect width="1000" height="640" fill="url(#town-sun)" />
          <ellipse
            cx="290"
            cy="90"
            rx="240"
            ry="75"
            fill={isNight ? "#064e3b" : "#bbf7d0"}
            opacity={isNight ? 0.35 : 0.45}
          />
          <path
            d="M 0 495 Q 140 470 235 555 Q 305 615 360 640 L 0 640 Z"
            fill="url(#coast-water)"
          />
          <circle
            cx="525"
            cy="410"
            r="86"
            fill="none"
            stroke={isNight ? "#f472b6" : "#fda4af"}
            strokeWidth="2"
            strokeDasharray="6 6"
            opacity="0.45"
          />

          {isNight &&
            NIGHT_STARS.map(([sx, sy]) => (
              <circle key={`${sx}-${sy}`} cx={sx} cy={sy} r="2" fill="#e0f2fe" opacity="0.75" />
            ))}
          {isRainy &&
            RAIN_DROPS_X.map((rx) => (
              <line
                key={rx}
                x1={rx}
                y1="20"
                x2={rx - 18}
                y2="75"
                stroke="#60a5fa"
                strokeWidth="1.5"
                opacity="0.35"
              />
            ))}

          {visibleEdges.map((edge) => {
            const p1 = SCENE_LAYOUT[edge.source];
            const p2 = SCENE_LAYOUT[edge.target];
            if (!p1 || !p2) return null;
            const highlighted =
              activeFocusSceneId !== null &&
              (edge.source === activeFocusSceneId || edge.target === activeFocusSceneId);
            const mx = (p1.x + p2.x) / 2;
            const my = (p1.y + p2.y) / 2;
            return (
              <g key={`${edge.source}-${edge.target}`}>
                <line
                  x1={p1.x}
                  y1={p1.y}
                  x2={p2.x}
                  y2={p2.y}
                  stroke={highlighted ? "#ff7a94" : isNight ? "#94a3b8" : "#cbd5e1"}
                  strokeWidth={highlighted ? 3 : 1.75}
                  strokeDasharray={highlighted ? "" : "5 5"}
                  opacity={highlighted ? 0.9 : 0.5}
                />
                {highlighted && (
                  <g transform={`translate(${mx}, ${my})`}>
                    <rect
                      x="-20"
                      y="-10"
                      width="40"
                      height="20"
                      rx="10"
                      fill="#ffffff"
                      stroke="#fda4af"
                      strokeWidth="1"
                    />
                    <text
                      textAnchor="middle"
                      dominantBaseline="central"
                      fontSize="10"
                      fontWeight="600"
                      fill="#be185d"
                    >
                      {edge.minutes}m
                    </text>
                  </g>
                )}
              </g>
            );
          })}

          {scenes.map((scene, idx) => {
            const pos = SCENE_LAYOUT[scene.id] ?? {
              x: 120 + (idx % 4) * 230,
              y: 120 + Math.floor(idx / 4) * 180,
              emoji: "📍",
              accent: "#ff7a94",
            };
            const isSelected = selectedSceneId === scene.id;
            const isDimmed = matchedSceneIds !== null && !matchedSceneIds.has(scene.id);
            const visibleChars = scene.characters.slice(0, 6);
            const extraCount = Math.max(0, scene.characters.length - visibleChars.length);

            return (
              <g
                key={scene.id}
                transform={`translate(${pos.x}, ${pos.y})`}
                opacity={isDimmed ? 0.3 : 1}
                className="cursor-pointer"
                onMouseEnter={() => onHoverScene(scene.id)}
                onMouseLeave={() => onHoverScene(null)}
                onClick={() => onSelectScene(scene.id)}
              >
                {scene.recent_story && (
                  <g transform="translate(0, -49)">
                    <rect
                      x="-74"
                      y="-11"
                      width="148"
                      height="21"
                      rx="10.5"
                      fill={isNight ? "rgba(251,113,133,0.92)" : "rgba(255,241,242,0.96)"}
                      stroke={isNight ? "#fda4af" : "#fda4af"}
                      strokeWidth="1"
                    />
                    <text
                      textAnchor="middle"
                      dominantBaseline="central"
                      fontSize="9.5"
                      fontWeight="600"
                      fill={isNight ? "#ffffff" : "#be123c"}
                    >
                      💬 {scene.recent_story.slice(0, 14)}
                      {scene.recent_story.length > 14 ? "…" : ""}
                    </text>
                  </g>
                )}
                {isSelected && (
                  <circle
                    r="54"
                    fill="none"
                    stroke={pos.accent}
                    strokeWidth="2.5"
                    strokeDasharray="6 4"
                    opacity="0.85"
                  />
                )}
                <rect
                  x="-66"
                  y="-34"
                  width="132"
                  height="68"
                  rx="20"
                  fill={isNight ? "rgba(30,41,59,0.9)" : "rgba(255,255,255,0.92)"}
                  stroke={isSelected ? pos.accent : scene.is_open ? "#e2e8f0" : "#fca5a5"}
                  strokeWidth={isSelected ? 2.5 : 1.5}
                />
                <text x="-46" y="-8" fontSize="20" textAnchor="middle" dominantBaseline="central">
                  {pos.emoji}
                </text>
                <text
                  x="-24"
                  y="-10"
                  fontSize="13"
                  fontWeight="700"
                  fill={isNight ? "#f8fafc" : "#334155"}
                >
                  {scene.name}
                </text>
                <text x="-24" y="8" fontSize="10" fill={scene.is_open ? "#10b981" : "#f43f5e"}>
                  {scene.is_open ? "营业中" : "已打烊"} · {scene.characters.length}/{scene.capacity}
                </text>
                <rect x="-54" y="21" width="108" height="4" rx="2" fill="#e2e8f0" />
                <rect
                  x="-54"
                  y="21"
                  width={Math.max(0, Math.min(108, Math.round(scene.crowdedness * 108)))}
                  height="4"
                  rx="2"
                  fill={
                    scene.crowdedness > 0.7
                      ? "#ef4444"
                      : scene.crowdedness > 0.3
                        ? "#f59e0b"
                        : "#10b981"
                  }
                />

                {extraCount > 0 && (
                  <g transform={`translate(${(visibleChars.length / 2) * 28 + 10}, 46)`}>
                    <circle r="11" fill="#475569" stroke="#ffffff" strokeWidth="1.5" />
                    <text
                      textAnchor="middle"
                      dominantBaseline="central"
                      fontSize="9"
                      fontWeight="700"
                      fill="#ffffff"
                    >
                      +{extraCount}
                    </text>
                  </g>
                )}
              </g>
            );
          })}

          {/* 全局平滑移动角色层：以 character.id 为稳定 key，场景切换时沿画布平滑滑行而非瞬移 */}
          {scenes.flatMap((scene, idx) => {
            const pos = SCENE_LAYOUT[scene.id] ?? {
              x: 120 + (idx % 4) * 230,
              y: 120 + Math.floor(idx / 4) * 180,
              emoji: "📍",
              accent: "#ff7a94",
            };
            const isDimmed = matchedSceneIds !== null && !matchedSceneIds.has(scene.id);
            const visibleChars = scene.characters.slice(0, 6);
            return visibleChars.map((ch, cIdx) => {
              const spread = (cIdx - (visibleChars.length - 1) / 2) * 28;
              const cx = pos.x + spread;
              const cy = pos.y + 46;
              const isCharSelected = selectedCharId === ch.id;
              const moodIcon = ch.mood ? MOOD_EMOJI[ch.mood] : undefined;
              return (
                <g
                  key={ch.id}
                  opacity={isDimmed ? 0.3 : 1}
                  className="cursor-pointer"
                  style={{
                    transform: `translate(${cx}px, ${cy}px)`,
                    transition: "transform 0.8s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.3s ease",
                  }}
                  onClick={(e) => {
                    e.stopPropagation();
                    onSelectCharacter(scene.id, ch.id);
                  }}
                >
                  <title>
                    {ch.name}
                    {ch.current_action_name ? ` · ${ch.current_action_name}` : ""}
                  </title>
                  <circle
                    r={isCharSelected ? 15 : 12.5}
                    fill={avatarColor(ch.id)}
                    stroke={isCharSelected ? "#fde047" : "#ffffff"}
                    strokeWidth={isCharSelected ? 3 : 2}
                  />
                  <text
                    textAnchor="middle"
                    dominantBaseline="central"
                    fontSize="11"
                    fontWeight="700"
                    fill="#ffffff"
                  >
                    {ch.name.slice(0, 1)}
                  </text>
                  {moodIcon && (
                    <text x="10" y="-10" fontSize="10" textAnchor="middle">
                      {moodIcon}
                    </text>
                  )}
                </g>
              );
            });
          })}
        </svg>
      </div>
    </GlassCard>
  );
}
