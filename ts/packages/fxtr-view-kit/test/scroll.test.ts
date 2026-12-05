import { act } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { scrollIntoPane } from "../src/index";

describe("scrollIntoPane", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("centres the element in the pane that scrolls it, and in no other box", () => {
    const outer = document.createElement("div");
    const pane = document.createElement("div");
    const element = document.createElement("div");
    pane.style.overflowY = "auto";
    outer.appendChild(pane).appendChild(element);
    document.body.appendChild(outer);
    Object.defineProperty(pane, "scrollHeight", { value: 5000 });
    Object.defineProperty(pane, "clientHeight", { value: 400 });
    Object.defineProperty(element, "offsetHeight", { value: 100 });
    // jsdom does no layout, and ignores a scroll. These boxes keep the scroll they are given.
    for (const box of [outer, pane]) {
      let top = 0;
      Object.defineProperty(box, "scrollTop", { get: () => top, set: (v: number) => void (top = v) });
    }
    vi.spyOn(pane, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 600, 400));
    vi.spyOn(element, "getBoundingClientRect").mockImplementation(() => new DOMRect(0, 2000 - pane.scrollTop, 600, 100));

    const cancel = scrollIntoPane(element);
    act(() => void vi.advanceTimersByTime(1200));
    expect(pane.scrollTop).toBe(2000 - (400 - 100) / 2);
    expect(outer.scrollTop).toBe(0);
    cancel();
    outer.remove();
  });
});
