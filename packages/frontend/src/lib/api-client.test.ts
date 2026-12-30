import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "@/stores/auth";
import { api } from "./api";
import { request } from "./api-client";

describe("api-client", () => {
  beforeEach(() => {
    localStorage.clear();
    useAuthStore.setState({
      token: "stale-jwt",
      userId: "resident",
      role: "admin",
      canAccessDirector: true,
      isAuthenticated: true,
    });
    localStorage.setItem("token", "stale-jwt");
    localStorage.setItem("user_id", "resident");
    localStorage.setItem("user_role", "admin");
    localStorage.setItem("api_key", "sk-stale");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.replaceState({}, "", "/");
  });

  it("在 /login 页收到 401 时仍同步清空 Zustand 内存态与 localStorage（含 api_key）", async () => {
    window.history.replaceState({}, "", "/login");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response(null, { status: 401, statusText: "Unauthorized" })),
    );

    await expect(request("/auth/me")).rejects.toThrow("未认证，请重新登录");

    const state = useAuthStore.getState();
    expect(state.isAuthenticated).toBe(false);
    expect(state.token).toBeNull();
    expect(state.role).toBe("viewer");
    expect(state.canAccessDirector).toBe(false);
    expect(localStorage.getItem("token")).toBeNull();
    expect(localStorage.getItem("api_key")).toBeNull();
  });

  it("收到 204 No Content 响应时安全返回 undefined", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 204 })));

    const res = await request<void>("/system/alerts/webhook", { method: "POST" });
    expect(res).toBeUndefined();
  });

  it("getHealth 遇到 502 HTML 错误页时抛出清晰 HTTP 错误而非 JSON 解析异常", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response("<html><body>502 Bad Gateway</body></html>", {
          status: 502,
          statusText: "Bad Gateway",
          headers: { "Content-Type": "text/html" },
        }),
      ),
    );

    await expect(api.getHealth()).rejects.toThrow("Bad Gateway");
  });

  it("speakCharacter 与纪念册导出遇到 401 时同样清空 Zustand 鉴权状态", async () => {
    window.history.replaceState({}, "", "/login");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response(null, { status: 401, statusText: "Unauthorized" })),
    );

    await expect(api.speakCharacter("char-1", "你好")).rejects.toThrow("未认证，请重新登录");
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(localStorage.getItem("api_key")).toBeNull();
  });

  it("收到 FastAPI 422 校验错误数组时格式化为可读消息而非 [object Object]", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            detail: [{ loc: ["body", "content"], msg: "String should have at least 1 character" }],
          }),
          { status: 422, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    await expect(request("/messages/send", { method: "POST" })).rejects.toThrow(
      "content: String should have at least 1 character",
    );
  });

  it("speakCharacter 收到 FastAPI 422 校验错误数组时同样格式化为可读消息", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            detail: [{ loc: ["body", "text"], msg: "String should have at most 500 characters" }],
          }),
          { status: 422, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    await expect(api.speakCharacter("char-1", "x".repeat(600))).rejects.toThrow(
      "text: String should have at most 500 characters",
    );
  });
});
