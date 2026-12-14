import { createFileRoute, Link } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { motion } from "framer-motion";
import { Clock, LayoutGrid, Map as MapIcon, RotateCcw, Search, Users, ZoomIn, ZoomOut } from "lucide-react";
import { EmptyState, ErrorDisplay, GlassCard, PageHeader, ProgressBar, SkeletonList } from "@/components/ui";
import { TownMapCanvas } from "@/components/map/TownMapCanvas";
import { TownMapInspector } from "@/components/map/TownMapInspector";
import {
  DEFAULT_WEATHER_META,
  getCrowdednessColor,
  SCENE_LAYOUT,
  WEATHER_LABELS,
} from "@/components/map/mapConstants";
import type { MapCharacter, MapScene } from "@/lib/api-types";
import { useMoveCharacter, useTownMap } from "@/lib/queries";
import { toast } from "@/stores/toast";

export const Route = createFileRoute("/map")({
  component: MapPage,
});

function MapPage() {
  const { data, isLoading, error } = useTownMap();
  const moveMutation = useMoveCharacter();

  const [viewMode, setViewMode] = useState<"canvas" | "grid">("canvas");
  const [selectedSceneId, setSelectedSceneId] = useState<string>("plaza");
  const [selectedCharId, setSelectedCharId] = useState<string | null>(null);
  const [hoveredSceneId, setHoveredSceneId] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [zoom, setZoom] = useState(1);

  const scenesById = useMemo(() => {
    const map = new Map<string, MapScene>();
    for (const s of data?.scenes ?? []) {
      map.set(s.id, s);
    }
    return map;
  }, [data]);

  const allCharacters = useMemo(() => {
    const list: MapCharacter[] = [];
    for (const s of data?.scenes ?? []) {
      list.push(...s.characters);
    }
    return list;
  }, [data]);

  const selectedScene = scenesById.get(selectedSceneId) ?? data?.scenes[0] ?? null;
  const selectedCharacter = selectedCharId
    ? (allCharacters.find((c) => c.id === selectedCharId) ?? null)
    : null;

  const queryLower = searchQuery.trim().toLowerCase();
  const matchedSceneIds = useMemo(() => {
    if (!queryLower) return null;
    const matched = new Set<string>();
    for (const s of data?.scenes ?? []) {
      const sceneHit = s.name.toLowerCase().includes(queryLower) || s.id.toLowerCase().includes(queryLower);
      const charHit = s.characters.some((c) => c.name.toLowerCase().includes(queryLower));
      if (sceneHit || charHit) matched.add(s.id);
    }
    return matched;
  }, [data, queryLower]);

  // 选中或悬停场景的邻接边（高亮并显示步行时间）
  const activeFocusSceneId = hoveredSceneId ?? selectedScene?.id ?? null;
  const adjacentMinutes = useMemo(() => {
    const map = new Map<string, number>();
    if (!activeFocusSceneId || !data) return map;
    for (const e of data.edges) {
      if (e.source === activeFocusSceneId) map.set(e.target, e.minutes);
      else if (e.target === activeFocusSceneId) map.set(e.source, e.minutes);
    }
    return map;
  }, [activeFocusSceneId, data]);

  // 视觉化道路骨架：仅默认绘制主干道（耗时 <= 6 分钟），选中场景时高亮其全部连通边
  const visibleEdges = useMemo(() => {
    if (!data) return [];
    return data.edges.filter((e) => {
      const isFocused =
        activeFocusSceneId !== null && (e.source === activeFocusSceneId || e.target === activeFocusSceneId);
      return isFocused || e.minutes <= 6;
    });
  }, [data, activeFocusSceneId]);

  const weatherMeta = WEATHER_LABELS[data?.world.weather ?? "sunny"] ?? DEFAULT_WEATHER_META;

  const handleQuickMove = (charId: string, toScene: string) => {
    moveMutation.mutate(
      { characterId: charId, toScene },
      {
        onSuccess: (res) => {
          toast.success(`已移动至 ${scenesById.get(res.to)?.name ?? res.to}`);
          setSelectedSceneId(res.to);
        },
        onError: (err) => {
          toast.error(err instanceof Error ? err.message : "移动失败（可能需管理员权限或场景未开放）");
        },
      },
    );
  };

  return (
    <div className="space-y-5 animate-fade-in-up">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <PageHeader
          title="小镇实时 2D 地图"
          subtitle="实时观察角色分布、当前行动、天气昼夜与场景拥挤度"
          icon="🗺️"
        />
        <div className="flex items-center gap-2 flex-wrap">
          <div className="relative">
            <Search className="w-4 h-4 text-twilight-400 absolute left-3 top-1/2 -translate-y-1/2" />
            <input
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="搜索角色或场景..."
              className="pl-9 pr-3 py-2 rounded-xl bg-white/70 border border-white/60 text-xs text-twilight-600 placeholder-twilight-300 focus:outline-none focus:border-sakura-300 w-44"
            />
          </div>
          <div className="inline-flex rounded-xl bg-white/60 border border-white/60 p-1">
            <button
              type="button"
              onClick={() => setViewMode("canvas")}
              className={`px-3 py-1.5 rounded-lg text-xs font-medium flex items-center gap-1.5 transition-all ${
                viewMode === "canvas"
                  ? "bg-gradient-to-r from-sakura-400 to-sakura-500 text-white shadow-sm"
                  : "text-twilight-500 hover:text-sakura-600"
              }`}
            >
              <MapIcon className="w-3.5 h-3.5" />
              2D 画布
            </button>
            <button
              type="button"
              onClick={() => setViewMode("grid")}
              className={`px-3 py-1.5 rounded-lg text-xs font-medium flex items-center gap-1.5 transition-all ${
                viewMode === "grid"
                  ? "bg-gradient-to-r from-sakura-400 to-sakura-500 text-white shadow-sm"
                  : "text-twilight-500 hover:text-sakura-600"
              }`}
            >
              <LayoutGrid className="w-3.5 h-3.5" />
              列表卡片
            </button>
          </div>
        </div>
      </div>

      {/* 世界状态顶部 HUD */}
      {data && (
        <div className="flex flex-wrap items-center gap-3 px-4 py-2.5 rounded-2xl bg-white/65 backdrop-blur-md border border-white/60 text-xs text-twilight-600 shadow-sm">
          <span className="inline-flex items-center gap-1.5 font-medium">
            <Clock className="w-3.5 h-3.5 text-sakura-500" />
            {data.world.world_time ? data.world.world_time.replace("T", " ").slice(0, 16) : "时钟待机"}
          </span>
          <span className="text-twilight-300">|</span>
          <span>
            {weatherMeta.emoji} {weatherMeta.label}
            {data.world.temperature != null ? ` · ${data.world.temperature}°C` : ""}
          </span>
          <span className="text-twilight-300">|</span>
          <span className="inline-flex items-center gap-1">
            <Users className="w-3.5 h-3.5 text-sky-soft-500" />
            活跃角色 {data.total_characters} 人
          </span>
          <span className="text-twilight-300">|</span>
          <span className="text-twilight-400">Tick #{data.world.tick_id}</span>
          {viewMode === "canvas" && (
            <div className="ml-auto flex items-center gap-1">
              <button
                type="button"
                onClick={() => setZoom((z) => Math.max(0.75, +(z - 0.15).toFixed(2)))}
                title="缩小"
                className="p-1.5 rounded-lg hover:bg-sakura-100/60 text-twilight-500"
              >
                <ZoomOut className="w-3.5 h-3.5" />
              </button>
              <span className="w-10 text-center font-mono text-[11px]">{Math.round(zoom * 100)}%</span>
              <button
                type="button"
                onClick={() => setZoom((z) => Math.min(1.45, +(z + 0.15).toFixed(2)))}
                title="放大"
                className="p-1.5 rounded-lg hover:bg-sakura-100/60 text-twilight-500"
              >
                <ZoomIn className="w-3.5 h-3.5" />
              </button>
              <button
                type="button"
                onClick={() => setZoom(1)}
                title="重置缩放"
                className="p-1.5 rounded-lg hover:bg-sakura-100/60 text-twilight-500"
              >
                <RotateCcw className="w-3.5 h-3.5" />
              </button>
            </div>
          )}
        </div>
      )}

      {isLoading && <SkeletonList count={4} />}
      {error && <ErrorDisplay error={error} />}
      {data && data.scenes.length === 0 && <EmptyState icon="🏝️" title="暂无场景数据" />}

      {data && data.scenes.length > 0 && viewMode === "canvas" && (
        <div className="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start">
          <div className="xl:col-span-8">
            <TownMapCanvas
              world={data.world}
              scenes={data.scenes}
              visibleEdges={visibleEdges}
              zoom={zoom}
              selectedSceneId={selectedScene?.id ?? null}
              selectedCharId={selectedCharId}
              activeFocusSceneId={activeFocusSceneId}
              matchedSceneIds={matchedSceneIds}
              onHoverScene={setHoveredSceneId}
              onSelectScene={(sceneId) => {
                setSelectedSceneId(sceneId);
                setSelectedCharId(null);
              }}
              onSelectCharacter={(sceneId, characterId) => {
                setSelectedSceneId(sceneId);
                setSelectedCharId(characterId);
              }}
            />
          </div>
          <div className="xl:col-span-4">
            <TownMapInspector
              scenes={data.scenes}
              scenesById={scenesById}
              selectedScene={selectedScene}
              selectedCharacter={selectedCharacter}
              selectedCharId={selectedCharId}
              adjacentMinutes={adjacentMinutes}
              moving={moveMutation.isPending}
              onSelectScene={(sceneId) => {
                setSelectedSceneId(sceneId);
                setSelectedCharId(null);
              }}
              onSelectCharacter={setSelectedCharId}
              onQuickMove={handleQuickMove}
            />
          </div>
        </div>
      )}

      {/* 列表卡片视图（兼容快速总览） */}
      {data && data.scenes.length > 0 && viewMode === "grid" && (
        <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-4">
          {data.scenes
            .filter((s) => matchedSceneIds === null || matchedSceneIds.has(s.id))
            .map((scene) => (
              <motion.div
                key={scene.id}
                initial={{ opacity: 0, y: 12 }}
                animate={{ opacity: 1, y: 0 }}
              >
                <GlassCard className="space-y-3 h-full">
                  <div className="flex items-start justify-between gap-2">
                    <h3 className="font-semibold text-sakura-600 truncate">
                      {SCENE_LAYOUT[scene.id]?.emoji ?? "📍"} {scene.name}
                    </h3>
                    <span
                      className={`shrink-0 px-2 py-0.5 rounded-full text-xs font-medium border ${getCrowdednessColor(
                        scene.crowdedness,
                      )}`}
                    >
                      {Math.round(scene.crowdedness * 100)}%
                    </span>
                  </div>
                  {scene.description && (
                    <p className="text-xs text-twilight-400 line-clamp-2">{scene.description}</p>
                  )}
                  <div className="text-xs text-twilight-400 flex items-center gap-2 flex-wrap">
                    <span className="px-1.5 py-0.5 rounded-lg bg-twilight-100 text-twilight-500">
                      {scene.type}
                    </span>
                    <span>
                      容量 {scene.characters.length}/{scene.capacity}
                    </span>
                    <span className={scene.is_open ? "text-emerald-600" : "text-rose-500"}>
                      {scene.is_open ? "开放" : "打烊"}
                    </span>
                  </div>
                  <ProgressBar
                    value={scene.crowdedness * 100}
                    color={scene.crowdedness > 0.7 ? "twilight" : "sakura"}
                  />
                  {scene.characters.length > 0 && (
                    <div className="flex flex-wrap gap-1 pt-1">
                      {scene.characters.map((ch) => (
                        <Link
                          key={ch.id}
                          to="/characters/$characterId"
                          params={{ characterId: ch.id }}
                          className="px-2 py-0.5 rounded-full text-[11px] bg-white/80 border border-sakura-200/60 text-twilight-600 hover:bg-sakura-50"
                        >
                          {ch.name}
                        </Link>
                      ))}
                    </div>
                  )}
                </GlassCard>
              </motion.div>
            ))}
        </div>
      )}
    </div>
  );
}
