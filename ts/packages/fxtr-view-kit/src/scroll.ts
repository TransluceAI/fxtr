// A view calls `scrollIntoPane` to show one element of the view, such as the part of an entity
// that the view's selector names. One call to `scrollIntoView` is not enough, for two reasons:
// - `scrollIntoView` scrolls every box around the element, sideways too, and so moves the
//   viewer's panes. `scrollIntoPane` scrolls only the nearest box that scrolls the element up and
//   down.
// - A pane that is just opening lays out its content over its first moments, and a scroll made
//   before then goes nowhere. `scrollIntoPane` scrolls again at each of `RETRY_MS`.

/** The gap kept above an element scrolled to the top of its pane, in px. */
const SCROLL_MARGIN = 6;

/** How long a glide takes, in ms, however far it goes. */
const GLIDE_MS = 500;

/** When the scroll is made again after the first one, in ms. */
const RETRY_MS = [50, 200, 500];

/** The nearest ancestor that scrolls an element up and down, or null if none does. */
function scrollerOf(element: HTMLElement): HTMLElement | null {
  for (let parent = element.parentElement; parent; parent = parent.parentElement) {
    const overflow = getComputedStyle(parent).overflowY;
    if ((overflow === "auto" || overflow === "scroll") && parent.scrollHeight > parent.clientHeight) return parent;
  }
  return null;
}

/** Scroll the pane of `element` once. If the element is shorter than the pane, it is centred. If
 *  it is taller, its top shows. */
function scrollOnce(element: HTMLElement): void {
  const scroller = scrollerOf(element);
  if (scroller === null) return;
  const top = element.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop;
  const room = scroller.clientHeight - element.offsetHeight;
  glide(scroller, top - (room > 0 ? room / 2 : SCROLL_MARGIN));
}

/** The glide each pane is making: its animation frame request, the timer that ends it, and
 *  where it ends. */
const gliding = new WeakMap<HTMLElement, { frame: number; timer: ReturnType<typeof setTimeout>; end: number }>();

/** Scroll `scroller` to `target`, easing out over `GLIDE_MS`.
 *
 *  - If a glide to the same place runs, this function does nothing.
 *  - If a glide to another place runs, this glide replaces it and starts where the pane is now.
 *  - If the reader asks for reduced motion, the pane jumps to the target.
 *  - A timer puts the pane at the target when the glide must be over. A hidden tab draws no
 *    frames, and the timer makes sure that the pane gets there all the same. */
function glide(scroller: HTMLElement, target: number): void {
  const end = Math.max(0, Math.min(target, scroller.scrollHeight - scroller.clientHeight));
  const start = scroller.scrollTop;
  const running = gliding.get(scroller);
  if (running !== undefined && Math.abs(running.end - end) < 1) return;
  if (running !== undefined) {
    cancelAnimationFrame(running.frame);
    clearTimeout(running.timer);
  }
  if (Math.abs(end - start) < 1) return;
  if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
    scroller.scrollTop = end;
    return;
  }
  const began = performance.now();
  const finish = () => {
    const current = gliding.get(scroller);
    if (current !== undefined) cancelAnimationFrame(current.frame);
    gliding.delete(scroller);
    scroller.scrollTop = end;
  };
  const timer = setTimeout(finish, GLIDE_MS + 50);
  const step = (now: number) => {
    const progress = Math.min(1, (now - began) / GLIDE_MS);
    scroller.scrollTop = start + (end - start) * (1 - (1 - progress) ** 3);
    if (progress < 1) gliding.set(scroller, { frame: requestAnimationFrame(step), timer, end });
    else {
      clearTimeout(timer);
      gliding.delete(scroller);
    }
  };
  gliding.set(scroller, { frame: requestAnimationFrame(step), timer, end });
}

/**
 * Scroll the pane that holds `element` up or down until `element` shows. Scroll again a few
 * times while a new pane settles.
 *
 * Call `scrollIntoPane` from an effect, and return its result, so that the retries stop when the
 * effect ends:
 * `useEffect(() => (marked.current ? scrollIntoPane(marked.current) : undefined), [selector])`.
 * Get `element` from a ref, not from a document id, because the page can show two views of one
 * entity.
 *
 * Args:
 *   element: The element to show. If `element` is shorter than the pane, the pane centres
 *     `element`. If `element` is taller, the pane shows the top of `element`.
 *
 * Returns:
 *   A function that cancels the retries that have not run yet.
 */
export function scrollIntoPane(element: HTMLElement): () => void {
  scrollOnce(element);
  const timers = RETRY_MS.map((delay) => setTimeout(() => scrollOnce(element), delay));
  return () => timers.forEach(clearTimeout);
}
