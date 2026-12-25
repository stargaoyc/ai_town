import { create } from "zustand";
import { useAuthStore } from "./auth";

export type AppViewMode = "companion" | "director";

const STORAGE_KEY = "ai_town_view_mode";

/**
 * 导演/运维专属路由集合：仅 admin / operator 角色可访问；
 * 普通陪伴居民（viewer）访问时由根路由守卫自动引导回首页，保持界面纯净与权限边界一致。
 */
const DIRECTOR_ONLY_PREFIXES = [
  "/admin",
  "/world",
  "/settings",
  "/monitoring",
  "/qq-monitor",
  "/actions",
  "/events",
  "/person-memory",
  "/vector-search",
  "/import",
  "/export",
] as const;

export function isDirectorRoute(pathname: string): boolean {
  const normalized =
    pathname.endsWith("/") && pathname.length > 1 ? pathname.slice(0, -1) : pathname;
  return DIRECTOR_ONLY_PREFIXES.some(
    (prefix) => normalized === prefix || normalized.startsWith(`${prefix}/`),
  );
}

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
 * 前端双视角状态（受 RBAC 角色约束，viewer 角色恒为 companion）：
 * - companion（居民模式）：聚焦 2D 小镇实况、拜访居民对话与通知防打扰；
 * - director（导演控制台）：仅 admin/operator 可切换，展开世界引擎、指标监控、日志与配置热更新等全部运维面板。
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

/** 返回受 RBAC 约束的当前有效视角：普通居民恒为 companion，管理员/运维可在两视角间切换。 */
export function useEffectiveViewMode(): AppViewMode {
  const canAccessDirector = useAuthStore((s) => s.canAccessDirector);
  const rawMode = useViewModeStore((s) => s.mode);
  return canAccessDirector && rawMode === "director" ? "director" : "companion";
}
