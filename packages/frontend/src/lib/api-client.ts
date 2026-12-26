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
    throw new Error(error.detail || `HTTP ${res.status}`);
  }
  if (res.status === 204) {
    return undefined as T;
  }
  return res.json();
}
