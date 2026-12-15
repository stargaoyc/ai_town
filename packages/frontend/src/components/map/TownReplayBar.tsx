import { History, Pause, Play, Radio } from "lucide-react";
import type { ReplayFrame } from "@/lib/api-types";

interface TownReplayBarProps {
  replayMode: boolean;
  hours: number;
  isLoading: boolean;
  frames: ReplayFrame[];
  frameIndex: number;
  playing: boolean;
  speedMs: number;
  onToggleReplay: (enabled: boolean) => void;
  onChangeHours: (hours: number) => void;
  onSeek: (index: number) => void;
  onTogglePlay: () => void;
  onCycleSpeed: () => void;
}

export function TownReplayBar({
  replayMode,
  hours,
  isLoading,
  frames,
  frameIndex,
  playing,
  speedMs,
  onToggleReplay,
  onChangeHours,
  onSeek,
  onTogglePlay,
  onCycleSpeed,
}: TownReplayBarProps) {
  const activeFrame = frames[frameIndex] ?? null;
  const speedLabel = speedMs <= 400 ? "4x" : speedMs <= 800 ? "2x" : "1x";

  return (
    <div className="rounded-2xl bg-white/65 backdrop-blur-md border border-white/60 px-4 py-2.5 shadow-sm space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex items-center gap-2">
          <div className="inline-flex rounded-xl bg-white/70 border border-white/60 p-0.5">
            <button
              type="button"
              onClick={() => onToggleReplay(false)}
              className={`px-2.5 py-1 rounded-lg font-medium inline-flex items-center gap-1 transition-all ${
                !replayMode
                  ? "bg-emerald-500 text-white shadow-sm"
                  : "text-twilight-500 hover:text-emerald-600"
              }`}
            >
              <Radio className="w-3 h-3" />
              实时
            </button>
            <button
              type="button"
              onClick={() => onToggleReplay(true)}
              className={`px-2.5 py-1 rounded-lg font-medium inline-flex items-center gap-1 transition-all ${
                replayMode
                  ? "bg-gradient-to-r from-twilight-400 to-sakura-400 text-white shadow-sm"
                  : "text-twilight-500 hover:text-sakura-600"
              }`}
            >
              <History className="w-3 h-3" />
              时间轴回放
            </button>
          </div>

          {replayMode && (
            <div className="inline-flex items-center gap-1">
              {[6, 24, 72].map((h) => (
                <button
                  key={h}
                  type="button"
                  onClick={() => onChangeHours(h)}
                  className={`px-2 py-0.5 rounded-lg border transition-colors ${
                    hours === h
                      ? "bg-sakura-100 text-sakura-600 border-sakura-300"
                      : "bg-white/60 text-twilight-400 border-white/60 hover:text-twilight-600"
                  }`}
                >
                  近 {h}h
                </button>
              ))}
            </div>
          )}
        </div>

        {replayMode && (
          <div className="flex items-center gap-2 text-twilight-500">
            {isLoading && <span className="text-twilight-400">正在加载历史轨迹...</span>}
            {!isLoading && frames.length === 0 && (
              <span className="text-twilight-400">该时间窗暂无状态历史快照</span>
            )}
            {activeFrame && (
              <>
                <span className="font-mono text-sakura-600 font-semibold">{activeFrame.label}</span>
                <span className="text-twilight-300">|</span>
                <span>
                  帧 {frameIndex + 1} / {frames.length}
                </span>
                {activeFrame.events.length > 0 && (
                  <span className="px-2 py-0.5 rounded-full bg-amber-100 text-amber-700 text-[11px]">
                    {activeFrame.events[0]}
                  </span>
                )}
              </>
            )}
          </div>
        )}
      </div>

      {replayMode && frames.length > 0 && (
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={onTogglePlay}
            className="p-1.5 rounded-xl bg-gradient-to-r from-sakura-400 to-twilight-400 text-white hover:shadow-sm transition-all"
            title={playing ? "暂停回放" : "播放回放"}
          >
            {playing ? <Pause className="w-3.5 h-3.5" /> : <Play className="w-3.5 h-3.5" />}
          </button>
          <button
            type="button"
            onClick={onCycleSpeed}
            className="px-2 py-1 rounded-lg bg-white/70 border border-white/60 text-[11px] font-mono text-twilight-600 hover:bg-sakura-50"
            title="切换回放倍速"
          >
            {speedLabel}
          </button>
          <input
            type="range"
            min={0}
            max={Math.max(0, frames.length - 1)}
            value={Math.min(frameIndex, Math.max(0, frames.length - 1))}
            onChange={(e) => onSeek(Number(e.target.value))}
            className="flex-1 h-2 rounded-full appearance-none bg-gradient-to-r from-twilight-200 to-sakura-200 accent-sakura-500 cursor-pointer"
          />
        </div>
      )}
    </div>
  );
}
