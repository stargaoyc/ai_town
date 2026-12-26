import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { createElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "@/stores/auth";
import { useChatSocket } from "./useChatSocket";

class MockWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;
  static instances: MockWebSocket[] = [];

  readonly url: string;
  readonly protocols: string | string[] | undefined;
  readyState = MockWebSocket.CONNECTING;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols = protocols;
    MockWebSocket.instances.push(this);
  }

  send(data: string) {
    this.sent.push(data);
  }

  close() {
    this.readyState = MockWebSocket.CLOSED;
  }

  emitOpen() {
    this.readyState = MockWebSocket.OPEN;
    this.onopen?.();
  }

  emitFrame(frame: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }

  emitClose(code: number) {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.({ code });
  }
}

function createWrapper(qc: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return createElement(QueryClientProvider, { client: qc }, children);
  };
}

describe("useChatSocket", () => {
  beforeEach(() => {
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket);
    useAuthStore.setState({
      token: "test-jwt",
      userId: "resident",
      role: "viewer",
      canAccessDirector: false,
      isAuthenticated: true,
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("流式拼接 reply_delta，并在收到 reply 时结算且刷新查询缓存", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
    const onReply = vi.fn();
    const onSettled = vi.fn();

    const { result } = renderHook(() => useChatSocket("char-1", { onReply, onSettled }), {
      wrapper: createWrapper(qc),
    });

    expect(MockWebSocket.instances).toHaveLength(1);
    const ws = MockWebSocket.instances[0]!;
    expect(ws.protocols).toEqual(["bearer", "test-jwt"]);

    act(() => ws.emitOpen());
    expect(result.current.status).toBe("open");

    let sent = false;
    act(() => {
      sent = result.current.send("早安呀");
    });
    expect(sent).toBe(true);
    expect(JSON.parse(ws.sent[0]!)).toEqual({ type: "message", content: "早安呀" });

    act(() => {
      ws.emitFrame({ type: "reply_start", character_id: "char-1" });
      ws.emitFrame({ type: "reply_delta", character_id: "char-1", delta: "早安，" });
      ws.emitFrame({ type: "reply_delta", character_id: "char-1", delta: "今天海风很舒服！" });
    });
    expect(result.current.streamingContent).toBe("早安，今天海风很舒服！");

    act(() => {
      ws.emitFrame({
        type: "reply",
        content: "早安，今天海风很舒服！",
        conversation_id: "conv-1",
        message_id: "msg-1",
        tokens: 42,
        cost: 0.001,
      });
    });

    expect(result.current.streamingContent).toBeNull();
    expect(onReply).toHaveBeenCalledTimes(1);
    expect(onSettled).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalled();
  });

  it("支持 cancel() 中断生成，并在 1006 意外断连时立即结算防锁死输入框", () => {
    vi.useFakeTimers();
    const qc = new QueryClient();
    const onSettled = vi.fn();
    const onError = vi.fn();

    const { result } = renderHook(() => useChatSocket("char-2", { onSettled, onError }), {
      wrapper: createWrapper(qc),
    });
    const ws = MockWebSocket.instances[0]!;
    act(() => ws.emitOpen());
    act(() => {
      ws.emitFrame({ type: "reply_start", character_id: "char-2" });
      ws.emitFrame({ type: "reply_delta", character_id: "char-2", delta: "正在思考..." });
    });

    act(() => {
      expect(result.current.cancel()).toBe(true);
    });
    expect(JSON.parse(ws.sent[0]!)).toEqual({ type: "cancel" });
    expect(result.current.streamingContent).toBeNull();

    // 模拟 1006 非正常掉线：必须触发 onSettled 解锁输入框，并安排重连
    act(() => ws.emitClose(1006));
    expect(result.current.status).toBe("closed");
    expect(onSettled).toHaveBeenCalledTimes(1);

    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(MockWebSocket.instances).toHaveLength(2);

    // 模拟 1008 鉴权失效：提示错误且不再重连
    const ws2 = MockWebSocket.instances[1]!;
    act(() => ws2.emitClose(1008));
    expect(onError).toHaveBeenCalledWith("会话鉴权已失效，请重新登录");
    act(() => {
      vi.advanceTimersByTime(30000);
    });
    expect(MockWebSocket.instances).toHaveLength(2);
  });

  it("仅在页面前台可见时每 30 秒发送 ping 心跳，后台标签页不阻断 Eco 降频", () => {
    vi.useFakeTimers();
    const qc = new QueryClient();
    let visibility: DocumentVisibilityState = "visible";
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => visibility,
    });

    renderHook(() => useChatSocket("char-3"), { wrapper: createWrapper(qc) });
    const ws = MockWebSocket.instances[0]!;
    act(() => ws.emitOpen());

    act(() => {
      vi.advanceTimersByTime(30_000);
    });
    expect(ws.sent.map((s) => JSON.parse(s))).toEqual([{ type: "ping" }]);

    // 切至后台隐藏态后，再过 30 秒不应继续发送 ping
    visibility = "hidden";
    act(() => {
      vi.advanceTimersByTime(30_000);
    });
    expect(ws.sent).toHaveLength(1);
  });
});
