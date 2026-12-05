// `HoverCard` shows a card of extra content while the reader hovers or focuses an element. Use it
// for any element that is not a chart's mark: a chip in text, a cell of a table. A chart shows its
// tooltip through `ChartFrame` instead.
//
// Each pane of the viewer is a scroll box, and a scroll box cuts off content that extends past its
// edges. So `HoverCard` shows the card as a manual popover, which the browser draws in its top
// layer, above every pane. `place` puts the card below the element, or above the element when
// the space below is too small, and keeps the card inside the window. When a pane scrolls,
// `place` runs again, so the card stays beside the element.
//
// The card stays open for `HIDE_DELAY_MS` after the pointer leaves the element. In that time the
// reader can move the pointer onto the card and scroll a long card.

import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import styles from "./hover_card.module.css";

/** The space between the element and its card, in px. */
const GAP = 4;
/** The smallest space between the card and an edge of the window, in px. */
const EDGE = 8;
/** How long the card stays open after the pointer or the focus leaves the element, in ms. */
const HIDE_DELAY_MS = 120;

/** Put `card` below `anchor`, or above `anchor` when the space below is too small. Keep `card`
 *  inside the window. */
function place(anchor: HTMLElement, card: HTMLElement): void {
  const box = anchor.getBoundingClientRect();
  const left = Math.max(EDGE, Math.min(box.left, window.innerWidth - card.offsetWidth - EDGE));
  const below = box.bottom + GAP;
  const fitsBelow = below + card.offsetHeight <= window.innerHeight - EDGE;
  card.style.left = `${left}px`;
  card.style.top = `${fitsBelow ? below : Math.max(EDGE, box.top - GAP - card.offsetHeight)}px`;
}

/**
 * Show `card` while the reader hovers or focuses `children`.
 *
 * The card's content mounts only while the card is open, so a view with many cards stays cheap.
 * Put nothing the reader must press in the card: a press on the element closes the card. Put
 * links beside the element instead.
 *
 * Args:
 *   children: The element that the reader hovers or focuses. It shows inline.
 *   card: The content of the card. If `card` is null, `children` shows alone, with no card.
 */
export function HoverCard({ children, card }: { children: ReactNode; card: ReactNode }) {
  const anchorRef = useRef<HTMLSpanElement>(null);
  const cardRef = useRef<HTMLSpanElement>(null);
  const hideTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const [open, setOpen] = useState(false);

  const show = () => {
    clearTimeout(hideTimer.current);
    setOpen(true);
  };
  const hideSoon = () => {
    clearTimeout(hideTimer.current);
    hideTimer.current = setTimeout(() => setOpen(false), HIDE_DELAY_MS);
  };
  const hideNow = () => {
    clearTimeout(hideTimer.current);
    setOpen(false);
  };

  useLayoutEffect(() => {
    const anchor = anchorRef.current;
    const element = cardRef.current;
    if (!open || !anchor || !element) return;
    // Without the popover API, the browser draws the card in the pane, and the pane can cut it off.
    if (typeof element.showPopover === "function") element.showPopover();
    const follow = () => place(anchor, element);
    follow();
    window.addEventListener("scroll", follow, true);
    window.addEventListener("resize", follow);
    return () => {
      window.removeEventListener("scroll", follow, true);
      window.removeEventListener("resize", follow);
      if (typeof element.hidePopover === "function" && element.matches(":popover-open")) element.hidePopover();
    };
  }, [open]);

  useEffect(() => () => clearTimeout(hideTimer.current), []);

  if (card === null) return <>{children}</>;
  return (
    <span
      ref={anchorRef}
      className={styles.anchor}
      onMouseEnter={show}
      onMouseLeave={hideSoon}
      onFocus={show}
      onBlur={hideSoon}
      onClick={hideNow}
    >
      {children}
      <span
        ref={cardRef}
        className={styles.card}
        role="tooltip"
        data-open={open}
        // React 18's types do not have the `popover` attribute, so the attribute goes in through a spread.
        {...({ popover: "manual" } as object)}
      >
        {open && card}
      </span>
    </span>
  );
}
