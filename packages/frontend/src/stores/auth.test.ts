import { beforeEach, describe, expect, it, vi } from "vitest";

// localStorage 桩：node 环境无 DOM 存储，auth store 初始化与持久化依赖它
const storage = new Map<string, string>();
const localStorageStub = {
  getItem: (k: string) => storage.get(k) ?? null,
  setItem: (k: string, v: string) => void storage.set(k, v),
  removeItem: (k: string) => void storage.delete(k),
};

vi.stubGlobal("localStorage", localStorageStub);

describe("useAuthStore", () => {
  beforeEach(() => {
    storage.clear();
    vi.resetModules();
  });

  it("初始状态：无 token 时未认证", async () => {
    const { useAuthStore } = await import("./auth");
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(useAuthStore.getState().token).toBeNull();
  });

  it("logout 清空凭证并落回未认证与最小权限 viewer", async () => {
    const { useAuthStore } = await import("./auth");
    useAuthStore.setState({
      token: "t",
      userId: "u",
      role: "admin",
      canAccessDirector: true,
      isAuthenticated: true,
    });
    useAuthStore.getState().logout();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(useAuthStore.getState().token).toBeNull();
    expect(useAuthStore.getState().role).toBe("viewer");
    expect(useAuthStore.getState().canAccessDirector).toBe(false);
    expect(storage.get("token")).toBeUndefined();
    expect(storage.get("user_role")).toBeUndefined();
  });

  it("login 成功时持久化 token 与 RBAC 角色（admin 解锁导演台，viewer 锁定陪伴模式）", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ token: "jwt-1", user_id: "admin", role: "admin" }), {
          status: 200,
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ token: "jwt-2", user_id: "resident", role: "viewer" }), {
          status: 200,
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    const { useAuthStore } = await import("./auth");
    const adminResult = await useAuthStore.getState().login("admin", "pw");
    expect(adminResult.success).toBe(true);
    expect(useAuthStore.getState().role).toBe("admin");
    expect(useAuthStore.getState().canAccessDirector).toBe(true);
    expect(storage.get("user_role")).toBe("admin");

    const viewerResult = await useAuthStore.getState().login("resident", "pw");
    expect(viewerResult.success).toBe(true);
    expect(useAuthStore.getState().role).toBe("viewer");
    expect(useAuthStore.getState().canAccessDirector).toBe(false);
    expect(storage.get("user_role")).toBe("viewer");
  });

  it("syncRole 从 /api/v1/auth/me 同步权威角色并更新导演权限", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ user_id: "ops", role: "operator", auth_method: "jwt" }), {
        status: 200,
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const { useAuthStore } = await import("./auth");
    useAuthStore.setState({
      token: "jwt-ops",
      userId: "ops",
      role: "viewer",
      canAccessDirector: false,
      isAuthenticated: true,
    });

    await useAuthStore.getState().syncRole();
    expect(useAuthStore.getState().role).toBe("operator");
    expect(useAuthStore.getState().canAccessDirector).toBe(true);
    expect(storage.get("user_role")).toBe("operator");
  });

  it("syncRole 收到 401 时自动登出并清空失效凭证", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response(JSON.stringify({ detail: "Expired" }), { status: 401 }));
    vi.stubGlobal("fetch", fetchMock);

    const { useAuthStore } = await import("./auth");
    storage.set("token", "expired-jwt");
    storage.set("user_role", "admin");
    useAuthStore.setState({
      token: "expired-jwt",
      userId: "admin",
      role: "admin",
      canAccessDirector: true,
      isAuthenticated: true,
    });

    await useAuthStore.getState().syncRole();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(useAuthStore.getState().token).toBeNull();
    expect(useAuthStore.getState().canAccessDirector).toBe(false);
    expect(storage.get("token")).toBeUndefined();
  });

  it("isDirectorRoute 严格区分导演运维路由与普通陪伴路由", async () => {
    const { isDirectorRoute } = await import("./viewMode");
    expect(isDirectorRoute("/admin")).toBe(true);
    expect(isDirectorRoute("/settings")).toBe(true);
    expect(isDirectorRoute("/world")).toBe(true);
    expect(isDirectorRoute("/monitoring")).toBe(true);
    expect(isDirectorRoute("/actions")).toBe(true);

    expect(isDirectorRoute("/")).toBe(false);
    expect(isDirectorRoute("/map")).toBe(false);
    expect(isDirectorRoute("/characters")).toBe(false);
    expect(isDirectorRoute("/characters/123")).toBe(false);
    expect(isDirectorRoute("/chat/123")).toBe(false);
    expect(isDirectorRoute("/notifications")).toBe(false);
  });

  it("login 失败（非 2xx）返回错误且不写入凭证", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response(JSON.stringify({ detail: "Bad credentials" }), { status: 401 }),
      );
    vi.stubGlobal("fetch", fetchMock);

    const { useAuthStore } = await import("./auth");
    const result = await useAuthStore.getState().login("admin", "wrong");

    expect(result.success).toBe(false);
    expect(result.error).toBe("Bad credentials");
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
  });

  it("loginDemoGuest 成功时写入最小权限 viewer 凭据，未开启（404）时返回错误", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ token: "guest-jwt", user_id: "guest_visitor", role: "viewer" }),
          { status: 200 },
        ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: "Demo guest login is disabled" }), {
          status: 404,
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    const { useAuthStore } = await import("./auth");
    const ok = await useAuthStore.getState().loginDemoGuest();
    expect(ok.success).toBe(true);
    expect(useAuthStore.getState().userId).toBe("guest_visitor");
    expect(useAuthStore.getState().role).toBe("viewer");
    expect(useAuthStore.getState().canAccessDirector).toBe(false);

    useAuthStore.getState().logout();
    const denied = await useAuthStore.getState().loginDemoGuest();
    expect(denied.success).toBe(false);
    expect(denied.error).toBe("Demo guest login is disabled");
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
  });

  it("syncRole 在请求途中用户已登出时丢弃陈旧响应，不反向覆写角色与本地存储", async () => {
    let resolveFetch!: (res: Response) => void;
    const fetchMock = vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          resolveFetch = resolve;
        }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const { useAuthStore } = await import("./auth");
    useAuthStore.setState({
      token: "old-jwt",
      userId: "admin",
      role: "admin",
      canAccessDirector: true,
      isAuthenticated: true,
    });

    const pending = useAuthStore.getState().syncRole();
    // 请求尚未返回时用户主动退出登录
    useAuthStore.getState().logout();
    resolveFetch(
      new Response(JSON.stringify({ user_id: "admin", role: "admin" }), { status: 200 }),
    );
    await pending;

    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(useAuthStore.getState().role).toBe("viewer");
    expect(useAuthStore.getState().canAccessDirector).toBe(false);
    expect(storage.get("user_role")).toBeUndefined();
  });

  it("login 遇到 FastAPI 422 校验错误数组时格式化为可读中文提示", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: [{ loc: ["body", "username"], msg: "Field required" }],
        }),
        { status: 422 },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    const { useAuthStore } = await import("./auth");
    const res = await useAuthStore.getState().login("admin", "pw");
    expect(res.success).toBe(false);
    expect(res.error).toBe("Field required");
  });
});
