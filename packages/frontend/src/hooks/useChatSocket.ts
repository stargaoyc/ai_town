import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useAuthStore } from "@/stores/auth";
import { queryKeys } from "@/lib/queries";

export type ChatSocketStatus = "idle" | "connecting" | "open" | "closed";

interface ReplyStartFrame {
  type: "reply_start";
  character_id: string;
}

interface ReplyDeltaFrame {
  type: "reply_delta";
  delta: string;
  character_id: string;
}

interface ReplyFrame {
  type: "reply";
  content: string;
  conversation_id: string;
  message_id: string;
  tokens: number;
  cost: number;
  error?: string | null;
}

interface ReplyCancelledFrame {
  type: "reply_cancelled";
  character_id: string;
}

interface ShareFrame {
  type: "share";
  content: string;
  character_name: string;
  character_id: string;
  timestamp: string;
}

interface ErrorFrame {
  type: "error";
  message: string;
}

type IncomingFrame =
  | ReplyStartFrame
  | ReplyDeltaFrame
  | ReplyFrame
  | ReplyCancelledFrame
  | ShareFrame
  | ErrorFrame
  | { type: "pong" }
  | { type: "connected"; character_id: string };

const MAX_RETRIES = 10;
const CHAT_PING_INTERVAL_MS = 30_000;

export function useChatSocket(
  characterId: string | undefined,
  options?: {
    onError?: (message: string) => void;
    onSettled?: () => void;
    onReply?: (frame: ReplyFrame) => void;
    onStreamStart?: () => void;
    onStreamDelta?: (delta: string) => void;
  },
) {
  const queryClient = useQueryClient();
  const token = useAuthStore((s) => s.token);
  const userId = useAuthStore((s) => s.userId);
  const [status, setStatus] = useState<ChatSocketStatus>("idle");
  const [streamingContent, setStreamingContent] = useState<string | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const qcRef = useRef(queryClient);
  qcRef.current = queryClient;
  const optionsRef = useRef(options);
  optionsRef.current = options;

  useEffect(() => {
    setStreamingContent(null);
    if (!characterId || !isAuthenticatedReady(token, userId)) {
      setStatus("idle");
      return;
    }

    let disposed = false;
    let authRejected = false;
    let retryCount = 0;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let pingTimer: ReturnType<typeof setInterval> | null = null;
    let ws: WebSocket | null = null;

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

    const connect = () => {
      clearRetryTimer();
      if (disposed) return;
      setStatus("connecting");
      const proto = window.location.protocol === "https:" ? "wss" : "ws";
      const url = `${proto}://${window.location.host}/ws/chat/${characterId}?user_id=${encodeURIComponent(userId ?? "")}&platform=web`;
      ws = new WebSocket(url, ["bearer", token ?? ""]);
      wsRef.current = ws;

      ws.onopen = () => {
        retryCount = 0;
        setStatus("open");
        clearPingTimer();
        // 仅在前台标签页可见时发送 ping 心跳，跨进程刷新 Redis 人类活跃戳且不阻断后台页 Eco 降频
        pingTimer = setInterval(() => {
          if (
            ws &&
            ws.readyState === WebSocket.OPEN &&
            (typeof document === "undefined" || document.visibilityState === "visible")
          ) {
            ws.send(JSON.stringify({ type: "ping" }));
          }
        }, CHAT_PING_INTERVAL_MS);
      };

      ws.onmessage = (event) => {
        try {
          const frame = JSON.parse(event.data as string) as IncomingFrame;
          if (frame.type === "reply_start") {
            setStreamingContent("");
            optionsRef.current?.onStreamStart?.();
          } else if (frame.type === "reply_delta") {
            setStreamingContent((prev) => (prev ?? "") + frame.delta);
            optionsRef.current?.onStreamDelta?.(frame.delta);
          } else if (frame.type === "reply" || frame.type === "share") {
            qcRef.current.invalidateQueries({ queryKey: queryKeys.messages(characterId) });
            qcRef.current.invalidateQueries({ queryKey: queryKeys.conversations });
            qcRef.current.invalidateQueries({
              queryKey: queryKeys.characterCommitments(characterId, userId ?? undefined),
            });
            if (frame.type === "reply") {
              setStreamingContent(null);
              optionsRef.current?.onReply?.(frame);
              optionsRef.current?.onSettled?.();
            }
          } else if (frame.type === "reply_cancelled") {
            setStreamingContent(null);
            qcRef.current.invalidateQueries({ queryKey: queryKeys.messages(characterId) });
            optionsRef.current?.onSettled?.();
          } else if (frame.type === "error") {
            setStreamingContent(null);
            optionsRef.current?.onError?.(frame.message);
            optionsRef.current?.onSettled?.();
          }
        } catch {
          // 非 JSON 帧忽略
        }
      };

      ws.onclose = (event) => {
        clearPingTimer();
        if (disposed) return;
        setStatus("closed");
        setStreamingContent(null);
        // 断线时务必结算等待态，避免生成中途掉线（如 1006）把输入框永久锁死在 isSending
        optionsRef.current?.onSettled?.();
        // 1008（策略/鉴权拒绝）属于确定性错误，停止指数重连风暴并按关闭原因给出准确提示
        if (event.code === 1008) {
          authRejected = true;
          const isInvalidCharacter = event.reason?.includes("character_id");
          optionsRef.current?.onError?.(
            isInvalidCharacter ? "角色 ID 无效，无法建立聊天连接" : "会话鉴权已失效，请重新登录",
          );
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
      wsRef.current = null;
    };
  }, [characterId, token, userId]);

  const send = (content: string, sendOptions?: { incognito?: boolean }): boolean => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    const payload: { type: "message"; content: string; incognito?: boolean } = {
      type: "message",
      content,
    };
    if (sendOptions?.incognito) {
      payload.incognito = true;
    }
    ws.send(JSON.stringify(payload));
    return true;
  };

  const cancel = (): boolean => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify({ type: "cancel" }));
    setStreamingContent(null);
    return true;
  };

  return { status, send, cancel, streamingContent };
}

function isAuthenticatedReady(token: string | null, userId: string | null): boolean {
  return Boolean(token && userId);
}
