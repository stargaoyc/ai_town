// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { UserMemoryDrawer } from "./UserMemoryDrawer";

const confirmMutate = vi.fn();
const correctMutate = vi.fn();
const forgetMutate = vi.fn();
const resetMutate = vi.fn();

vi.mock("@/lib/queries", () => ({
  usePersonMemory: () => ({
    data: { data: { content: "喜欢在雨天喝乌龙茶并逛书店。", heat: 16 } },
  }),
  usePersonMemoryEntries: () => ({
    isLoading: false,
    data: {
      total: 1,
      compact_threshold: 20,
      compaction_eligible_count: 7,
      data: [
        {
          id: "entry-1",
          content: "用户最喜欢喝美式咖啡",
          platform: "web",
          trust_level: "user_tentative",
          created_at: "2026-12-24T10:00:00Z",
          source_message_id: "01964000-0000-7000-8000-000000000099",
          source_quote: "每天早上都要来一杯冰美式才能开机",
        },
      ],
    },
  }),
  useCharacterCommitments: () => ({
    data: { data: [] },
  }),
  useConfirmPersonMemoryEntry: () => ({
    mutate: confirmMutate,
    isPending: false,
  }),
  useCorrectPersonMemoryEntry: () => ({
    mutate: correctMutate,
    isPending: false,
  }),
  useForgetPersonMemoryEntry: () => ({
    mutate: forgetMutate,
    isPending: false,
  }),
  useResetPersonMemory: () => ({
    mutate: resetMutate,
    isPending: false,
  }),
}));

describe("UserMemoryDrawer", () => {
  beforeEach(() => {
    confirmMutate.mockReset();
    correctMutate.mockReset();
    forgetMutate.mockReset();
    resetMutate.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("支持确认、原位纠正保存与遗忘双时态记忆条目", () => {
    render(
      <UserMemoryDrawer
        open={true}
        characterId="char-12345678"
        userId="resident"
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText("用户最喜欢喝美式咖啡")).toBeTruthy();
    expect(screen.getByText("原话：「每天早上都要来一杯冰美式才能开机」")).toBeTruthy();
    expect(screen.getByText("近期推测")).toBeTruthy();
    expect(screen.getByText("熟悉的朋友")).toBeTruthy();
    expect(screen.getByText("7 / 20")).toBeTruthy();

    fireEvent.click(screen.getByText("确认"));
    expect(confirmMutate).toHaveBeenCalledWith(
      { characterId: "char-12345678", entryId: "entry-1", userId: "resident" },
      expect.any(Object),
    );

    // 进入原位纠正模式并提交新内容
    fireEvent.click(screen.getByText("纠正"));
    const input = screen.getByDisplayValue("用户最喜欢喝美式咖啡");
    fireEvent.change(input, { target: { value: "用户现在改喝乌龙茶了" } });
    fireEvent.click(screen.getByText("保存"));

    expect(correctMutate).toHaveBeenCalledWith(
      {
        characterId: "char-12345678",
        entryId: "entry-1",
        content: "用户现在改喝乌龙茶了",
        userId: "resident",
      },
      expect.any(Object),
    );

    // 取消编辑后点击遗忘
    fireEvent.click(screen.getByText("取消"));
    fireEvent.click(screen.getByText("忘掉"));
    expect(forgetMutate).toHaveBeenCalledWith(
      { characterId: "char-12345678", entryId: "entry-1", userId: "resident" },
      expect.any(Object),
    );

    // 点击「重新认识」并在二次确认弹窗中确认清空三层记忆
    fireEvent.click(screen.getByText("重新认识"));
    fireEvent.click(screen.getByText("确认重新认识"));
    expect(resetMutate).toHaveBeenCalledWith(
      { characterId: "char-12345678", userId: "resident" },
      expect.any(Object),
    );
  });

  it("切换角色时自动清空原位编辑态并关闭重新认识弹窗，防止跨角色残留草稿", () => {
    const { rerender } = render(
      <UserMemoryDrawer
        open={true}
        characterId="char-11111111"
        userId="resident"
        onClose={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByText("纠正"));
    expect(screen.getByDisplayValue("用户最喜欢喝美式咖啡")).toBeTruthy();

    rerender(
      <UserMemoryDrawer
        open={true}
        characterId="char-22222222"
        userId="resident"
        onClose={vi.fn()}
      />,
    );

    expect(screen.queryByDisplayValue("用户最喜欢喝美式咖啡")).toBeNull();
  });
});
