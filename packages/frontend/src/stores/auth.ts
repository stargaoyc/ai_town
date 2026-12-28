import { create } from "zustand";

export type UserRole = "viewer" | "operator" | "admin";

export function normalizeRole(raw: unknown): UserRole {
  if (raw === "admin" || raw === "operator" || raw === "viewer") return raw;
  return "viewer";
}

export function canAccessDirectorRole(role: UserRole | null | undefined): boolean {
  return role === "admin" || role === "operator";
}

/**
 * 从 JWT Payload 安全解析 role claim（仅用于前端 UI 视角分流，后端接口始终以服务端验签为准）。
 */
export function extractRoleFromJwt(token: string | null): UserRole {
  if (!token) return "viewer";
  const parts = token.split(".");
  if (parts.length !== 3 || !parts[1]) return "viewer";
  try {
    const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), "=");
    const json = typeof atob === "function" ? atob(padded) : "";
    if (!json) return "viewer";
    const parsed = JSON.parse(json) as { role?: unknown };
    return normalizeRole(parsed.role);
  } catch {
    return "viewer";
  }
}

function formatAuthError(detail: unknown, fallback: string): string {
  if (typeof detail === "string" && detail.trim()) return detail.trim();
  if (Array.isArray(detail) && detail.length > 0) {
    const msgs = detail
      .map((item) => {
        if (typeof item === "string") return item.trim();
        if (item && typeof item === "object" && "msg" in item) {
          const msg = String((item as { msg?: unknown }).msg ?? "").trim();
          return msg;
        }
        return "";
      })
      .filter(Boolean);
    if (msgs.length > 0) return msgs.join("；");
  }
  return fallback;
}

function readInitialRole(token: string | null): UserRole {
  const saved = localStorage.getItem("user_role");
  if (saved) return normalizeRole(saved);
  return extractRoleFromJwt(token);
}

interface AuthState {
  token: string | null;
  userId: string | null;
  role: UserRole;
  canAccessDirector: boolean;
  isAuthenticated: boolean;
  login: (username: string, password: string) => Promise<{ success: boolean; error?: string }>;
  loginDemoGuest: () => Promise<{ success: boolean; error?: string }>;
  logout: () => void;
  init: () => void;
  syncRole: () => Promise<void>;
}

const initialToken = localStorage.getItem("token");
const initialRole = readInitialRole(initialToken);

export const useAuthStore = create<AuthState>((set, get) => ({
  token: initialToken,
  userId: localStorage.getItem("user_id"),
  role: initialRole,
  canAccessDirector: canAccessDirectorRole(initialRole),
  isAuthenticated: !!initialToken,

  login: async (username: string, password: string) => {
    try {
      const res = await fetch("/api/v1/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({ detail: "Login failed" }));
        return { success: false, error: formatAuthError(data.detail, `HTTP ${res.status}`) };
      }
      const data = await res.json();
      const role = data.role ? normalizeRole(data.role) : extractRoleFromJwt(data.token ?? null);
      localStorage.setItem("token", data.token);
      localStorage.setItem("user_id", data.user_id);
      localStorage.setItem("user_role", role);
      set({
        token: data.token,
        userId: data.user_id,
        role,
        canAccessDirector: canAccessDirectorRole(role),
        isAuthenticated: true,
      });
      return { success: true };
    } catch {
      return { success: false, error: "网络错误，请检查后端服务是否启动" };
    }
  },

  loginDemoGuest: async () => {
    try {
      const res = await fetch("/api/v1/auth/demo-guest", {
        method: "POST",
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({ detail: "访客试玩未启用" }));
        return { success: false, error: formatAuthError(data.detail, `HTTP ${res.status}`) };
      }
      const data = await res.json();
      const role = data.role ? normalizeRole(data.role) : "viewer";
      localStorage.setItem("token", data.token);
      localStorage.setItem("user_id", data.user_id);
      localStorage.setItem("user_role", role);
      set({
        token: data.token,
        userId: data.user_id,
        role,
        canAccessDirector: canAccessDirectorRole(role),
        isAuthenticated: true,
      });
      return { success: true };
    } catch {
      return { success: false, error: "网络错误，请检查后端服务是否启动" };
    }
  },

  logout: () => {
    localStorage.removeItem("token");
    localStorage.removeItem("user_id");
    localStorage.removeItem("user_role");
    localStorage.removeItem("api_key");
    set({
      token: null,
      userId: null,
      role: "viewer",
      canAccessDirector: false,
      isAuthenticated: false,
    });
  },

  init: () => {
    const token = localStorage.getItem("token");
    if (token) {
      const role = readInitialRole(token);
      set({
        token,
        userId: localStorage.getItem("user_id"),
        role,
        canAccessDirector: canAccessDirectorRole(role),
        isAuthenticated: true,
      });
    }
  },

  syncRole: async () => {
    const token = get().token;
    if (!token) return;
    try {
      const res = await fetch("/api/v1/auth/me", {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (res.status === 401) {
        if (get().token !== token) return;
        get().logout();
        if (typeof window !== "undefined" && window.location.pathname !== "/login") {
          window.location.replace("/login");
        }
        return;
      }
      if (!res.ok) return;
      const data = (await res.json()) as { user_id?: string; role?: unknown };
      // 防止在途请求返回时已退出或切换账号，避免陈旧响应反向覆写当前登录态
      if (get().token !== token) return;
      const role = normalizeRole(data.role);
      localStorage.setItem("user_role", role);
      set({
        userId: data.user_id ?? get().userId,
        role,
        canAccessDirector: canAccessDirectorRole(role),
      });
    } catch {
      // 网络波动时沿用本地解码角色，不阻断页面渲染
    }
  },
}));
