import { create } from "zustand";

export type AppViewMode = "companion" | "director";

const STORAGE_KEY = "ai_town_view_mode";

function readInitialMode(): AppViewMode {
  if (typeof window === "undefined") return "companion";
  const saved = window.localStorage.getItem(STORAGE_KEY);
  return saved === "director" ? "director" : "companion";
}

interface ViewModeState {
  mode: AppViewMode;
  setMode: (mode: AppViewMode) => void;
  toggleMode: () => void;
}

/**
 * 前端双视角状态：
 * - companion（居民模式）：聚焦 2D 小镇实况、拜访居民对话与通知防打扰；
 * - director（导演控制台）：展开世界引擎、指标监控、日志、配置热更新等全部运维面板。
 */
export const useViewModeStore = create<ViewModeState>((set, get) => ({
  mode: readInitialMode(),
  setMode: (mode) => {
    if (typeof window !== "undefined") {
      window.localStorage.setItem(STORAGE_KEY, mode);
    }
    set({ mode });
  },
  toggleMode: () => {
    const next: AppViewMode = get().mode === "companion" ? "director" : "companion";
    get().setMode(next);
  },
}));
