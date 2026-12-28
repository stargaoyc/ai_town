import { useAuthStore } from "@/stores/auth";

export const BASE_URL = "/api/v1";

export function getToken(): string | null {
  return localStorage.getItem("token");
}

export function getApiKey(): string | null {
  return localStorage.getItem("api_key");
}

export function buildAuthHeaders(extra?: Record<string, string>): Record<string, string> {
  const headers: Record<string, string> = { ...extra };
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const apiKey = getApiKey();
  if (apiKey) headers["X-API-Key"] = apiKey;
  return headers;
}

export function handleUnauthorized(): never {
  // 同步清空 Zustand 内存态与 localStorage，避免当前已在 /login（不触发整页重载）时残留旧鉴权态
  useAuthStore.getState().logout();
  if (window.location.pathname !== "/login") {
    window.location.replace("/login");
  }
  throw new Error("未认证，请重新登录");
}

/**
 * 统一格式化 FastAPI 错误响应 detail（兼容字符串与 422 校验错误数组，避免渲染 [object Object]）。
 */
export function formatErrorDetail(detail: unknown, fallback: string): string {
  if (typeof detail === "string" && detail.trim()) {
    return detail.trim();
  }
  if (Array.isArray(detail) && detail.length > 0) {
    const msgs = detail
      .map((item) => {
        if (typeof item === "string") return item.trim();
        if (item && typeof item === "object" && "msg" in item) {
          const msg = String((item as { msg?: unknown }).msg ?? "").trim();
          const loc = Array.isArray((item as { loc?: unknown }).loc)
            ? (item as { loc: unknown[] }).loc.slice(-1)[0]
            : null;
          return loc ? `${String(loc)}: ${msg}` : msg;
        }
        return "";
      })
      .filter(Boolean);
    if (msgs.length > 0) return msgs.join("；");
  }
  return fallback;
}

export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const headers = buildAuthHeaders({
    "Content-Type": "application/json",
    ...(options?.headers as Record<string, string>),
  });

  const res = await fetch(`${BASE_URL}${path}`, { ...options, headers });
  if (!res.ok) {
    if (res.status === 401) {
      handleUnauthorized();
    }
    const error = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(formatErrorDetail(error?.detail, `HTTP ${res.status}`));
  }
  if (res.status === 204) {
    return undefined as T;
  }
  return res.json();
}
