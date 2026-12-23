import { useState } from "react";
import { ChevronDown, Sparkles } from "lucide-react";

interface MemoryCuesChipProps {
  cues: string[];
}

/**
 * 回复气泡下方的轻量「回忆线索」可折叠微标签：
 * 让用户直观感知角色本轮回复调用了哪些关于你或小镇的记忆。
 */
export function MemoryCuesChip({ cues }: MemoryCuesChipProps) {
  const [expanded, setExpanded] = useState(false);
  if (cues.length === 0) return null;

  return (
    <div className="mt-1.5">
      <button
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium bg-sakura-50/90 text-sakura-600 border border-sakura-200/70 hover:bg-sakura-100/80 transition-colors"
      >
        <Sparkles className="w-2.5 h-2.5" />
        <span>💭 回忆线索 · {cues.length}</span>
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
