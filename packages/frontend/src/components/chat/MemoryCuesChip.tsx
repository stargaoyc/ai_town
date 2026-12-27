import { useState } from "react";
import { ChevronDown, Sparkles } from "lucide-react";
import { useEffectiveViewMode } from "@/stores/viewMode";

interface MemoryCuesChipProps {
  cues: string[];
}

/**
 * 回复气泡下方的轻量「回忆线索」可折叠微标签：
 * - companion 视角：遵循自然延续原则，仅呈极克制微图标，按需点击展开查看记忆来源；
 * - director 视角：直接显示「回忆线索 · N」便于观测调试。
 */
export function MemoryCuesChip({ cues }: MemoryCuesChipProps) {
  const [expanded, setExpanded] = useState(false);
  const isDirectorView = useEffectiveViewMode() === "director";
  if (cues.length === 0) return null;

  return (
    <div className="mt-1.5">
      <button
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        title="查看这句回复关联的记忆线索"
        className={
          isDirectorView
            ? "inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium bg-sakura-50/90 text-sakura-600 border border-sakura-200/70 hover:bg-sakura-100/80 transition-colors"
            : "inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[10px] text-twilight-300 hover:text-sakura-500 hover:bg-sakura-50/60 transition-colors"
        }
      >
        <Sparkles className="w-2.5 h-2.5" />
        <span>{isDirectorView ? `💭 回忆线索 · ${cues.length}` : "记忆来源"}</span>
        <ChevronDown
          className={`w-2.5 h-2.5 transition-transform ${expanded ? "rotate-180" : ""}`}
        />
      </button>
      {expanded && (
        <div className="mt-1 space-y-1 rounded-xl bg-white/75 border border-sakura-200/50 px-2.5 py-1.5 text-[11px] text-twilight-500">
          {cues.map((cue) => (
            <div key={cue} className="leading-snug">
              · {cue}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
