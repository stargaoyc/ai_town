import { useEffect, useState } from "react";
import { Activity, RotateCcw, Save, Sliders } from "lucide-react";
import { ConfirmDialog, ErrorDisplay, GlassCard, LoadingSpinner } from "@/components/ui";
import { useConfig, useResetConfig, useUpdateConfig } from "@/lib/queries";
import { toast } from "@/stores/toast";

interface RuntimeConfigCardProps {
  isAdmin: boolean;
}

const ENUM_CONFIG_OPTIONS: Readonly<
  Record<string, ReadonlyArray<{ value: string; label: string }>>
> = {
  world_clock_mode: [
    { value: "accelerated", label: "accelerated（加速推演）" },
    { value: "realtime", label: "realtime（1:1 现实同步）" },
  ],
  log_level: [
    { value: "debug", label: "debug" },
    { value: "info", label: "info" },
    { value: "warning", label: "warning" },
    { value: "error", label: "error" },
  ],
};

export function RuntimeConfigCard({ isAdmin }: RuntimeConfigCardProps) {
  const { data: configData, isLoading: configLoading, error: configError } = useConfig();
  const updateConfig = useUpdateConfig();
  const resetConfig = useResetConfig();

  const configItems = configData?.data ?? [];
  const [editValues, setEditValues] = useState<Record<string, unknown>>({});
  const [hasEdits, setHasEdits] = useState(false);
  const [pendingResetKey, setPendingResetKey] = useState<string | null>(null);

  useEffect(() => {
    if (configItems.length > 0 && !hasEdits) {
      const vals: Record<string, unknown> = {};
      configItems.forEach((item) => {
        vals[item.key] = item.current;
      });
      setEditValues(vals);
    }
  }, [configItems, hasEdits]);

  const isConfigFieldDirty = (cfg: (typeof configItems)[number]): boolean => {
    if (!(cfg.key in editValues)) return false;
    const rawVal = editValues[cfg.key];
    if (cfg.type === "int" || cfg.type === "float") {
      const strVal = String(rawVal ?? "").trim();
      if (!strVal || strVal.endsWith(".")) return strVal !== String(cfg.current ?? "");
      const parsed = Number(strVal);
      if (!Number.isFinite(parsed)) return true;
      if (cfg.type === "int" && !Number.isInteger(parsed)) return true;
      return parsed !== cfg.current;
    }
    return rawVal !== cfg.current;
  };

  const hasActualChanges = configItems.some(isConfigFieldDirty);

  useEffect(() => {
    if (hasEdits && !hasActualChanges && configItems.length > 0) {
      setHasEdits(false);
    }
  }, [hasEdits, hasActualChanges, configItems.length]);

  const handleSaveConfig = () => {
    const updates: Record<string, unknown> = {};
    for (const item of configItems) {
      const rawVal = editValues[item.key];
      if (item.type === "int" || item.type === "float") {
        const strVal = String(rawVal ?? "").trim();
        if (!strVal) {
          toast.error(`「${item.label}」不能为空`);
          return;
        }
        const parsed = Number(strVal);
        if (!Number.isFinite(parsed)) {
          toast.error(`「${item.label}」请输入有效数字`);
          return;
        }
        if (item.type === "int" && !Number.isInteger(parsed)) {
          toast.error(`「${item.label}」请输入整数`);
          return;
        }
        if (parsed !== item.current) {
          updates[item.key] = parsed;
        }
      } else if (rawVal !== item.current) {
        updates[item.key] = rawVal;
      }
    }
    if (Object.keys(updates).length === 0) return;
    updateConfig.mutate(updates, {
      onSuccess: () => {
        setHasEdits(false);
        toast.success("配置已保存");
      },
      onError: (err) => {
        toast.error(err instanceof Error ? err.message : "配置保存失败");
      },
    });
  };

  const handleResetConfig = (key: string) => {
    const targetItem = configItems.find((c) => c.key === key);
    resetConfig.mutate(key, {
      onSuccess: () => {
        if (targetItem) {
          setEditValues((prev) => ({ ...prev, [key]: targetItem.default }));
        }
        toast.success("已重置为默认值");
      },
      onError: (err) => {
        toast.error(err instanceof Error ? err.message : "重置配置失败");
      },
    });
  };

  return (
    <>
      <GlassCard hover={false}>
        <div className="flex items-center justify-between mb-4 flex-wrap gap-2">
          <h3 className="font-semibold text-sakura-600 flex items-center gap-2 text-lg">
            <Sliders className="w-5 h-5" />
            运行时配置
          </h3>
          <div className="flex items-center gap-2">
            {hasActualChanges && (
              <span className="text-xs text-amber-600 flex items-center gap-1">
                <Activity className="w-3 h-3" />
                有未保存的修改
              </span>
            )}
            <button
              type="button"
              onClick={handleSaveConfig}
              disabled={!isAdmin || !hasActualChanges || updateConfig.isPending}
              className={`px-4 py-1.5 rounded-xl text-xs font-medium flex items-center gap-1.5 transition-all ${
                isAdmin && hasActualChanges && !updateConfig.isPending
                  ? "bg-sakura-100 text-sakura-600 hover:bg-sakura-200 shadow-sm"
                  : "bg-gray-100 text-gray-400 cursor-not-allowed"
              }`}
            >
              <Save className="w-3.5 h-3.5" />
              {!isAdmin ? "仅管理员可保存" : updateConfig.isPending ? "保存中..." : "保存配置"}
            </button>
          </div>
        </div>
        <p className="text-xs text-twilight-400 mb-4">
          修改后点击保存即可生效，无需重启服务。环境变量值为默认值，Redis 覆盖值为当前运行值。
        </p>
        {configItems.length > 0 && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            {configItems.map((cfg) => {
              const isOverridden = cfg.overridden;
              const isChanged = isConfigFieldDirty(cfg);
              return (
                <div
                  key={cfg.key}
                  className={`p-3 rounded-xl border transition-all ${
                    isChanged ? "bg-amber-50/60 border-amber-200/50" : "bg-white/40 border-white/30"
                  }`}
                >
                  <div className="flex items-center justify-between mb-2">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-medium text-twilight-600">{cfg.label}</span>
                      {isOverridden && (
                        <span className="text-xs text-sakura-500 px-1.5 py-0.5 rounded bg-sakura-50">
                          已覆盖
                        </span>
                      )}
                    </div>
                    {isAdmin && isOverridden && (
                      <button
                        type="button"
                        onClick={() => setPendingResetKey(cfg.key)}
                        disabled={resetConfig.isPending}
                        className="text-xs text-twilight-400 hover:text-sakura-500 flex items-center gap-1 transition-colors"
                        aria-label={`重置 ${cfg.label} 为默认值`}
                        title="重置为默认值"
                      >
                        <RotateCcw className="w-3 h-3" />
                        重置
                      </button>
                    )}
                  </div>
                  <div className="flex items-center gap-2">
                    {cfg.type === "bool" ? (
                      <button
                        type="button"
                        disabled={!isAdmin}
                        onClick={() => {
                          if (!isAdmin) return;
                          setEditValues((prev) => ({ ...prev, [cfg.key]: !prev[cfg.key] }));
                          setHasEdits(true);
                        }}
                        role="switch"
                        aria-checked={Boolean(editValues[cfg.key])}
                        aria-label={cfg.label}
                        className={`relative w-12 h-6 rounded-full transition-colors ${
                          editValues[cfg.key] ? "bg-sakura-400" : "bg-gray-300"
                        } ${!isAdmin ? "opacity-60 cursor-not-allowed" : ""}`}
                      >
                        <span
                          className={`absolute top-0.5 left-0.5 w-5 h-5 rounded-full bg-white shadow-sm transition-transform ${
                            editValues[cfg.key] ? "translate-x-6" : ""
                          }`}
                        />
                      </button>
                    ) : cfg.type === "float" || cfg.type === "int" ? (
                      <input
                        type="number"
                        disabled={!isAdmin}
                        step={cfg.type === "float" ? "0.01" : "1"}
                        value={String(editValues[cfg.key] ?? "")}
                        onChange={(e) => {
                          if (!isAdmin) return;
                          // 编辑态保留原始字符串，允许自由清空重输或键入小数点（如 "0."），保存时统一转数值校验
                          setEditValues((prev) => ({ ...prev, [cfg.key]: e.target.value }));
                          setHasEdits(true);
                        }}
                        className="flex-1 px-3 py-1.5 rounded-lg bg-white/60 border border-sakura-200/40 text-twilight-600 text-sm focus:outline-none focus:ring-2 focus:ring-sakura-400/30 disabled:opacity-60 disabled:cursor-not-allowed"
                      />
                    ) : ENUM_CONFIG_OPTIONS[cfg.key] ? (
                      <select
                        disabled={!isAdmin}
                        value={String(editValues[cfg.key] ?? "")}
                        onChange={(e) => {
                          if (!isAdmin) return;
                          setEditValues((prev) => ({ ...prev, [cfg.key]: e.target.value }));
                          setHasEdits(true);
                        }}
                        className="flex-1 px-3 py-1.5 rounded-lg bg-white/60 border border-sakura-200/40 text-twilight-600 text-sm focus:outline-none focus:ring-2 focus:ring-sakura-400/30 disabled:opacity-60 disabled:cursor-not-allowed"
                      >
                        {ENUM_CONFIG_OPTIONS[cfg.key]?.map((opt) => (
                          <option key={opt.value} value={opt.value}>
                            {opt.label}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        type="text"
                        disabled={!isAdmin}
                        value={String(editValues[cfg.key] ?? "")}
                        onChange={(e) => {
                          if (!isAdmin) return;
                          setEditValues((prev) => ({ ...prev, [cfg.key]: e.target.value }));
                          setHasEdits(true);
                        }}
                        className="flex-1 px-3 py-1.5 rounded-lg bg-white/60 border border-sakura-200/40 text-twilight-600 text-sm focus:outline-none focus:ring-2 focus:ring-sakura-400/30 disabled:opacity-60 disabled:cursor-not-allowed"
                      />
                    )}
                    <span className="text-xs text-twilight-300 font-mono shrink-0">
                      默认: {String(cfg.default)}
                    </span>
                  </div>
                  <div className="text-xs text-twilight-300 mt-1 font-mono">{cfg.key}</div>
                </div>
              );
            })}
          </div>
        )}
        {configLoading && configItems.length === 0 && <LoadingSpinner text="正在加载配置..." />}
        {configError && configItems.length === 0 && <ErrorDisplay error={configError as Error} />}
        {updateConfig.isError && <ErrorDisplay error={updateConfig.error as Error} />}
      </GlassCard>

      <ConfirmDialog
        open={pendingResetKey !== null}
        title="重置配置项"
        description={
          pendingResetKey
            ? `将「${configItems.find((c) => c.key === pendingResetKey)?.label ?? pendingResetKey}」恢复为环境变量默认值，Redis 覆盖将被移除。`
            : ""
        }
        confirmText="确认重置"
        onConfirm={() => {
          if (pendingResetKey !== null) handleResetConfig(pendingResetKey);
          setPendingResetKey(null);
        }}
        onCancel={() => setPendingResetKey(null)}
      />
    </>
  );
}
