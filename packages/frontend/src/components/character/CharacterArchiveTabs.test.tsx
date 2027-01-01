// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CharacterArchiveTabs } from "./CharacterArchiveTabs";

const useMemoriesMock = vi.fn();
const usePlansMock = vi.fn();
const useReflectionsMock = vi.fn();
const useDiariesMock = vi.fn();
const useRelationsMock = vi.fn();
const useStateHistoryMock = vi.fn();

vi.mock("@/lib/queries", () => ({
  useMemories: (...args: unknown[]) => useMemoriesMock(...args),
  usePlans: (...args: unknown[]) => usePlansMock(...args),
  useReflections: (...args: unknown[]) => useReflectionsMock(...args),
  useDiaries: (...args: unknown[]) => useDiariesMock(...args),
  useRelations: (...args: unknown[]) => useRelationsMock(...args),
  useStateHistory: (...args: unknown[]) => useStateHistoryMock(...args),
}));

vi.mock("@/stores/viewMode", () => ({
  useEffectiveViewMode: () => "companion",
}));

function makeEmptyQuery() {
  return { data: { data: [] }, isLoading: false, isFetching: false, error: null };
}

describe("CharacterArchiveTabs", () => {
  beforeEach(() => {
    useMemoriesMock.mockImplementation((_cid: string, limit: number) => ({
      isLoading: false,
      isFetching: false,
      error: null,
      data: {
        data: Array.from({ length: limit }, (_, idx) => ({
          id: `mem-${idx + 1}`,
          content: `第 ${idx + 1} 条记忆`,
          importance: 7,
          timestamp: "2026-12-30T10:00:00Z",
        })),
      },
    }));
    usePlansMock.mockReturnValue(makeEmptyQuery());
    useReflectionsMock.mockReturnValue(makeEmptyQuery());
    useDiariesMock.mockReturnValue(makeEmptyQuery());
    useRelationsMock.mockReturnValue(makeEmptyQuery());
    useStateHistoryMock.mockReturnValue(makeEmptyQuery());
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("支持加载更多记忆并在切换角色时重置标签与分页窗口", () => {
    const { rerender } = render(<CharacterArchiveTabs characterId="char-a" />);

    expect(useMemoriesMock).toHaveBeenLastCalledWith("char-a", 20, true);
    fireEvent.click(screen.getByText("加载更多记忆"));
    expect(useMemoriesMock).toHaveBeenLastCalledWith("char-a", 40, true);

    fireEvent.click(screen.getByText("计划"));
    expect(usePlansMock).toHaveBeenLastCalledWith("char-a", true);

    rerender(<CharacterArchiveTabs characterId="char-b" />);
    expect(useMemoriesMock).toHaveBeenLastCalledWith("char-b", 20, true);
    expect(usePlansMock).toHaveBeenLastCalledWith("char-b", false);
  });

  it("请求失败且无缓存数据时展示错误提示", () => {
    useMemoriesMock.mockReturnValue({
      isLoading: false,
      isFetching: false,
      error: new Error("memory_fetch_failed"),
      data: undefined,
    });

    render(<CharacterArchiveTabs characterId="char-err" />);
    expect(screen.getByText(/memory_fetch_failed/)).toBeTruthy();
  });

  it("陪伴视角自动过滤历史遗留的 [工具调用] 原始字典记忆条目", () => {
    useMemoriesMock.mockReturnValue({
      isLoading: false,
      isFetching: false,
      error: null,
      data: {
        data: [
          {
            id: "mem-raw",
            content: "[工具调用] shop.list_items({'category': 'food'}) → {'items': [",
            importance: 6,
            timestamp: "2026-12-30T10:00:00Z",
          },
          {
            id: "mem-clean",
            content: "去商店逛了逛食物区，看到有面包、饭团、蛋糕。",
            importance: 3,
            timestamp: "2026-12-30T10:05:00Z",
          },
        ],
      },
    });

    render(<CharacterArchiveTabs characterId="char-filter" />);
    expect(screen.queryByText(/\[工具调用\]/)).toBeNull();
    expect(screen.getByText("去商店逛了逛食物区，看到有面包、饭团、蛋糕。")).toBeTruthy();
  });
});
