import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { create } from "zustand";
import { handleUnauthorized } from "@/lib/api-client";
import { queryKeys } from "@/lib/queries";
import { useAuthStore } from "@/stores/auth";

interface NotificationUnreadState {
  unread: number;
  setUnread: (count: number) => void;
}

/** 跨导航栏共享的实时未读通知计数（由 /ws/dashboard 推送与通知页查询双向同步）。 */
export const useNotificationUnreadStore = create<NotificationUnreadState>((set) => ({
  unread: 0,
  setUnread: (count) => set({ unread: Math.max(0, count) }),
}));

type DashboardMessage = {
  type: "dashboard";
  world: {
    tick_id: number;
    world_time: string;
    weather: string;
    temperature: number | null;
    day_phase?: string | null;
  };
  notifications_unread: number;
  scene_counts?: Record<string, number>;
};

const MAX_RETRIES = 10;
const DASHBOARD_PING_INTERVAL_MS = 30_000;

/**
 * 订阅 /ws/dashboard 实时推送，收到帧即失效对应 react-query 缓存，
 * 让 useWorld/useHealth/useNotifications 等立即重取最新数据。
 *
 * 服务端每 5 秒推一帧（仅在有订阅者时采集），取代前端各自 5s/10s 轮询。
 * 断线自动指数退避重连；未登录时不建立连接。
 */
export function useDashboardSocket() {
  const queryClient = useQueryClient();
  const token = useAuthStore((s) => s.token);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);

  // 用 ref 持有 queryClient，避免把不稳定的依赖放进 connect 闭包
  const qcRef = useRef(queryClient);
  qcRef.current = queryClient;
  const lastUnreadRef = useRef<number | null>(null);
  const lastSceneSigRef = useRef<string | null>(null);
  const lastTickRef = useRef<number | null>(null);

  useEffect(() => {
    // 账号/令牌切换时重置增量比对基线，避免跨账号复用旧未读数或旧场景签名
    lastUnreadRef.current = null;
    lastSceneSigRef.current = null;
    lastTickRef.current = null;
    if (!isAuthenticated || !token) return;

    let ws: WebSocket | null = null;
    let retryCount = 0;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let pingTimer: ReturnType<typeof setInterval> | null = null;
    let disposed = false;
    let authRejected = false;

    const clearRetryTimer = () => {
      if (retryTimer) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
    };

    const clearPingTimer = () => {
      if (pingTimer) {
        clearInterval(pingTimer);
        pingTimer = null;
      }
    };

    const applyFrame = (msg: DashboardMessage) => {
      const worldChanged = qcRef.current.getQueryData(queryKeys.world) !== undefined;
      if (worldChanged) {
        qcRef.current.setQueryData(queryKeys.world, (old: unknown) => {
          if (!old || typeof old !== "object") return old;
          const prev = old as { temperature?: number; day_phase?: string | null };
          return {
            ...old,
            tick_id: msg.world.tick_id,
            world_time: msg.world.world_time,
            weather: msg.world.weather,
            temperature: msg.world.temperature ?? prev.temperature,
            day_phase: msg.world.day_phase ?? prev.day_phase,
          };
        });
      }
      // 同步本地健康缓存中的 world_tick，避免每 5s 收到 WS 帧就反向触发 HTTP /health 轮询
      qcRef.current.setQueryData(queryKeys.health, (old: unknown) =>
        old && typeof old === "object" ? { ...old, world_tick: msg.world.tick_id } : old,
      );

      useNotificationUnreadStore.getState().setUnread(msg.notifications_unread);
      if (lastUnreadRef.current !== null && lastUnreadRef.current !== msg.notifications_unread) {
        qcRef.current.invalidateQueries({ queryKey: queryKeys.notificationsAll });
      }
      lastUnreadRef.current = msg.notifications_unread;

      // 世界推进或场景人数变化时，自动刷新 2D 地图、场景列表与首页小镇速报
      const sceneSig = msg.scene_counts
        ? JSON.stringify(Object.entries(msg.scene_counts).sort(([a], [b]) => a.localeCompare(b)))
        : "";
      const tickChanged = lastTickRef.current !== null && lastTickRef.current !== msg.world.tick_id;
      const scenesChanged =
        lastSceneSigRef.current !== null && lastSceneSigRef.current !== sceneSig;
      if (tickChanged || scenesChanged) {
        qcRef.current.invalidateQueries({ queryKey: queryKeys.townMap });
        qcRef.current.invalidateQueries({ queryKey: queryKeys.scenes });
        qcRef.current.invalidateQueries({ queryKey: queryKeys.townDigestAll });
      }
      lastTickRef.current = msg.world.tick_id;
      lastSceneSigRef.current = sceneSig;
    };

    const connect = () => {
      clearRetryTimer();
      if (disposed) return;
      const proto = window.location.protocol === "https:" ? "wss" : "ws";
      const url = `${proto}://${window.location.host}/ws/dashboard`;
      // token 经 Sec-WebSocket-Protocol 子协议传递（服务端约定
      // "bearer, <token>"），不再拼进 URL——访问日志/代理不会记录凭据
      ws = new WebSocket(url, ["bearer", token]);

      // 连接成功即复位重试计数，并仅在前台标签页可见时每 30s 发一次 ping 心跳，
      // 供 API 副本跨进程刷新 Redis 人类活跃戳（避免独立 Worker 误判 Eco，同时不让后台静置页架空 Eco）
      ws.onopen = () => {
        retryCount = 0;
        clearPingTimer();
        pingTimer = setInterval(() => {
          if (
            ws &&
            ws.readyState === WebSocket.OPEN &&
            (typeof document === "undefined" || document.visibilityState === "visible")
          ) {
            ws.send(JSON.stringify({ type: "ping" }));
          }
        }, DASHBOARD_PING_INTERVAL_MS);
        console.debug("[ws/dashboard] connected");
      };

      ws.onmessage = (event) => {
        try {
          const parsed = JSON.parse(event.data as string) as DashboardMessage | { type: "pong" };
          if (parsed.type === "dashboard") applyFrame(parsed);
        } catch {
          // 非 JSON 帧忽略
        }
      };

      ws.onclose = (event) => {
        clearPingTimer();
        if (disposed) return;
        // 1008 为服务端鉴权拒绝（token 过期/无效），停止重连风暴并清理过期鉴权态引导重新登录
        if (event.code === 1008) {
          authRejected = true;
          try {
            handleUnauthorized();
          } catch {
            // handleUnauthorized 固定抛错供请求层中断，此处已清理登录态并跳转
          }
          return;
        }
        if (retryCount < MAX_RETRIES) {
          const delay = Math.min(1000 * 2 ** retryCount, 30000);
          retryCount += 1;
          retryTimer = setTimeout(connect, delay);
        }
      };
    };

    const handleOnline = () => {
      if (disposed || authRejected) return;
      if (!ws || ws.readyState === WebSocket.CLOSED) {
        clearRetryTimer();
        retryCount = 0;
        connect();
      }
    };
    window.addEventListener("online", handleOnline);

    connect();

    return () => {
      disposed = true;
      window.removeEventListener("online", handleOnline);
      clearRetryTimer();
      clearPingTimer();
      if (ws) {
        ws.onclose = null;
        ws.close();
      }
    };
  }, [isAuthenticated, token]);
}
