import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HoverCard } from "../src/index";

describe("HoverCard", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("mounts the card's content only while the element is hovered", () => {
    render(<HoverCard card={<b>event 154</b>}><button type="button">154</button></HoverCard>);
    expect(screen.queryByText("event 154")).toBeNull();
    fireEvent.mouseEnter(screen.getByRole("button").parentElement!);
    expect(screen.getByText("event 154")).toBeTruthy();
    fireEvent.mouseLeave(screen.getByRole("button").parentElement!);
    // The card stays open for a moment, so the pointer can move onto it.
    expect(screen.getByText("event 154")).toBeTruthy();
    act(() => void vi.advanceTimersByTime(200));
    expect(screen.queryByText("event 154")).toBeNull();
  });

  it("opens on focus, and closes when the element is pressed", () => {
    render(<HoverCard card="event 154"><button type="button">154</button></HoverCard>);
    fireEvent.focus(screen.getByRole("button"));
    expect(screen.getByRole("tooltip").textContent).toBe("event 154");
    fireEvent.click(screen.getByRole("button"));
    expect(screen.getByRole("tooltip", { hidden: true }).textContent).toBe("");
  });

  it("keeps the card inside the window, below the element when there is room", () => {
    Object.defineProperty(window, "innerWidth", { configurable: true, value: 1000 });
    Object.defineProperty(window, "innerHeight", { configurable: true, value: 800 });
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(360);
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(100);
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect(900, 200, 30, 16));
    render(<HoverCard card="event 154"><button type="button">154</button></HoverCard>);
    fireEvent.mouseEnter(screen.getByRole("button").parentElement!);
    const card = screen.getByRole("tooltip");
    expect(card.style.left).toBe(`${1000 - 360 - 8}px`);
    expect(card.style.top).toBe(`${216 + 4}px`);
  });

  it("moves the card with the element when a pane scrolls", () => {
    let elementTop = 200;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(() => new DOMRect(10, elementTop, 30, 16));
    render(<HoverCard card="event 154"><button type="button">154</button></HoverCard>);
    fireEvent.mouseEnter(screen.getByRole("button").parentElement!);
    elementTop = 100;
    fireEvent.scroll(document);
    expect(screen.getByRole("tooltip").style.top).toBe(`${116 + 4}px`);
  });

  it("shows the element alone when there is no card", () => {
    render(<HoverCard card={null}><button type="button">154</button></HoverCard>);
    expect(screen.queryByRole("tooltip", { hidden: true })).toBeNull();
  });
});
