import { RefreshCw, Terminal } from "lucide-react";
import { ErrorDisplay, GlassCard, LoadingSpinner } from "@/components/ui";
import type { LogEntry } from "@/lib/api";

function formatLogTime(ts?: string): string {
  if (!ts) return "";
  try {
    const date = new Date(ts);
    if (Number.isNaN(date.getTime())) return ts;
    return date.toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return ts;
  }
}

const LEVEL_COLORS: Record<string, { rowBg: string; text: string; icon: string }> = {
  debug: { rowBg: "bg-gray-800/40", text: "text-gray-400", icon: "🔍" },
  info: { rowBg: "bg-sky-900/30", text: "text-sky-soft-400", icon: "ℹ️" },
  warning: { rowBg: "bg-amber-900/30", text: "text-amber-400", icon: "⚠️" },
  warn: { rowBg: "bg-amber-900/30", text: "text-amber-400", icon: "⚠️" },
  error: { rowBg: "bg-red-900/30", text: "text-red-400", icon: "❌" },
  critical: { rowBg: "bg-red-950/60", text: "text-red-300", icon: "🔥" },
};

const DEFAULT_LEVEL = { rowBg: "bg-gray-800/40", text: "text-gray-400", icon: "📝" };

interface LogViewerCardProps {
  logs: LogEntry[];
  source?: string | undefined;
  isLoading: boolean;
  error: unknown;
  logLevel: string | undefined;
  logLines: number;
  onChangeLevel: (level: string | undefined) => void;
  onChangeLines: (lines: number) => void;
}

export function LogViewerCard({
  logs,
  source,
  isLoading,
  error,
  logLevel,
  logLines,
  onChangeLevel,
  onChangeLines,
}: LogViewerCardProps) {
  return (
    <GlassCard hover={false}>
      <div className="flex items-center justify-between flex-wrap gap-3 mb-4">
        <h3 className="font-semibold text-twilight-500 flex items-center gap-2 text-lg">
          <Terminal className="w-5 h-5 text-sakura-500" />
          系统日志
        </h3>
        <div className="flex items-center gap-2 flex-wrap">
          <div className="flex gap-1 p-1 rounded-xl bg-white/40 border border-white/50">
            {["all", "info", "warning", "error"].map((lv) => (
              <button
                key={lv}
                type="button"
                onClick={() => onChangeLevel(lv === "all" ? undefined : lv)}
                className={`px-3 py-1 rounded-lg text-xs font-medium transition-all ${
                  (logLevel ?? "all") === lv
                    ? "bg-sakura-100 text-sakura-600 shadow-sm"
                    : "text-twilight-400 hover:bg-white/50"
                }`}
              >
                {lv === "all" ? "全部" : lv}
              </button>
            ))}
          </div>
          <select
            value={logLines}
            onChange={(e) => onChangeLines(Number(e.target.value))}
            className="px-3 py-1.5 rounded-xl bg-white/60 border border-sakura-200/60 text-twilight-600 text-xs focus:outline-none focus:ring-2 focus:ring-sakura-400/30"
          >
            <option value={50}>50 行</option>
            <option value={100}>100 行</option>
            <option value={200}>200 行</option>
            <option value={500}>500 行</option>
          </select>
          <span className="text-xs text-twilight-400 flex items-center gap-1">
            <RefreshCw className="w-3 h-3 animate-spin" style={{ animationDuration: "5s" }} />
            自动刷新
          </span>
        </div>
      </div>

      {source && <div className="text-xs text-twilight-300 mb-3 font-mono">📄 {source}</div>}

      {isLoading && logs.length === 0 && <LoadingSpinner text="正在加载日志..." />}
      {Boolean(error) && <ErrorDisplay error={error as Error} />}

      {logs.length > 0 && (
        <div className="max-h-[600px] overflow-y-auto rounded-xl bg-gray-900/90 border border-white/10 p-3 space-y-1 font-mono text-xs">
          {logs.map((log, idx) => {
            const level = (log.level ?? "info").toLowerCase();
            const lc = LEVEL_COLORS[level] ?? LEVEL_COLORS.info ?? DEFAULT_LEVEL;
            const event = String(log.event ?? log.message ?? JSON.stringify(log));
            const otherFields = Object.entries(log)
              .filter(([k]) => !["timestamp", "level", "event", "message"].includes(k))
              .slice(0, 4);
            return (
              <div
                key={idx}
                className={`flex items-start gap-2 px-2 py-1 rounded-lg hover:bg-white/5 ${lc.rowBg}`}
              >
                <span className="text-gray-500 shrink-0">{formatLogTime(log.timestamp)}</span>
                <span className={`shrink-0 font-bold ${lc.text}`}>
                  {level.toUpperCase().padEnd(7)}
                </span>
                <span className="text-gray-200 break-all">
                  {event}
                  {otherFields.length > 0 && (
                    <span className="text-gray-500 ml-2">
                      {otherFields
                        .map(
                          ([k, v]) =>
                            `${k}=${typeof v === "string" ? v.slice(0, 50) : (JSON.stringify(v)?.slice(0, 50) ?? "")}`,
                        )
                        .join(" ")}
                    </span>
                  )}
                </span>
              </div>
            );
          })}
        </div>
      )}

      {logs.length === 0 && !isLoading && !error && (
        <div className="text-center py-12 text-twilight-400">
          <Terminal className="w-12 h-12 mx-auto mb-3 opacity-30" />
          <p>暂无日志记录</p>
        </div>
      )}
    </GlassCard>
  );
}
