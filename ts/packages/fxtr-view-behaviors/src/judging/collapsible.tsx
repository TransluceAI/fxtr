// A part of a judging view that opens and closes (`Collapsible`): a section of a judgment's
// conversation (request_sections.tsx), or a group of its answer's tree (judgment.tsx). A part
// starts open or closed as its view sets it. The conversation pane and the answer view put
// expand all and collapse all beside their section headings (`ExpandAllButtons`). These open or close all of
// the view's parts at once, through `useExpandAll` and `ExpandAllScope`. Between two such changes,
// the reader opens and closes each part. The state is React state, so the view loses it when it
// unmounts.

import styles from "./judging.module.css";
import { createContext, useCallback, useContext, useState, type ReactNode, type SyntheticEvent } from "react";

/** A view's last change to all of its parts at once. `open` is true if the change opened them
 *  all, and false if it closed them all. `count` is the number of such changes. It is 0 before
 *  the first change. */
export interface ExpandAllState {
  readonly open: boolean;
  readonly count: number;
}

/** The state before a view changes all of its parts. */
const NO_CHANGE: ExpandAllState = { open: false, count: 0 };

const ExpandAllContext = createContext<ExpandAllState>(NO_CHANGE);

/** The state of a view's expand all and collapse all. Returns the view's last change to all of
 *  its parts, for `ExpandAllScope`, and a function that makes a new change: `true` opens all the
 *  parts, and `false` closes them. */
export function useExpandAll(): [ExpandAllState, (open: boolean) => void] {
  const [all, setAll] = useState(NO_CHANGE);
  const change = useCallback((open: boolean) => setAll((last) => ({ open, count: last.count + 1 })), []);
  return [all, change];
}

/** Each `Collapsible` under this scope follows `value`, the view's last change to all of its
 *  parts. Without a scope, a part changes only when the reader opens or closes it. */
export function ExpandAllScope({ value, children }: { value: ExpandAllState; children: ReactNode }) {
  return <ExpandAllContext.Provider value={value}>{children}</ExpandAllContext.Provider>;
}

/** Controls beside a section heading. `onChange` gets `true` to open all parts, and `false`
 *  to close them. */
export function ExpandAllButtons({ onChange }: { onChange: (open: boolean) => void }) {
  return (
    <div className={styles["expandAll"]}>
      <button type="button" className={styles["textButton"]} onClick={() => onChange(true)}>Expand all</button>
      <span aria-hidden="true">·</span>
      <button type="button" className={styles["textButton"]} onClick={() => onChange(false)}>Collapse all</button>
    </div>
  );
}

/** A part that opens and closes: a `<details>` element with `summary` in its `<summary>`. The
 *  part starts open if `initiallyOpen` is true. When its view opens or closes all of its parts
 *  (`ExpandAllScope`), the part follows. After that, the reader can open or close it again. A part
 *  that mounts after such a change starts as the change set it. */
export function Collapsible({ className, initiallyOpen = false, summary, children }: {
  className: string | undefined;
  initiallyOpen?: boolean;
  summary: ReactNode;
  children: ReactNode;
}) {
  const all = useContext(ExpandAllContext);
  // The reader's last change to this part, with the count of the view's changes at that time.
  const [own, setOwn] = useState<ExpandAllState>({ open: initiallyOpen, count: NO_CHANGE.count });
  const open = own.count === all.count ? own.open : all.open;
  // When the reader presses the summary, the browser opens or closes the element and then sends
  // a `toggle` event. This handler keeps that change. A change that came from `open` is already
  // in `open`, so the handler does not change the state for it.
  const onToggle = (event: SyntheticEvent<HTMLDetailsElement>) => {
    const now = event.currentTarget.open;
    if (now !== open) setOwn({ open: now, count: all.count });
  };
  return (
    <details className={className} open={open} onToggle={onToggle}>
      <summary>{summary}</summary>
      {children}
    </details>
  );
}
