import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { CharacterAvatar } from "./CharacterAvatar";

describe("CharacterAvatar", () => {
  it("切换角色 avatarUrl 后自动重置破图状态，不残留旧角色的失败态", () => {
    const { rerender } = render(
      <CharacterAvatar name="林汐" avatarUrl="https://img.local/broken.png" />,
    );

    const img1 = screen.getByRole("img", { name: "林汐" });
    fireEvent.error(img1);
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.getByText("林")).toBeTruthy();

    rerender(<CharacterAvatar name="春树" avatarUrl="https://img.local/valid.png" />);
    const img2 = screen.getByRole("img", { name: "春树" }) as HTMLImageElement;
    expect(img2.getAttribute("src")).toBe("https://img.local/valid.png");
  });
});
