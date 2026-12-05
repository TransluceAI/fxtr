/**
 * The detail view's keys, which step back and forward through the panels opened:
 *
 * - `[` closes the last browsing panel in the sequence (usually the one opened last) and keeps it
 *   on a recently-closed stack.
 * - `]` reopens what the last close put on the stack, where it was.
 * - Escape twice, within `DOUBLE_ESCAPE_MS`, closes every browsing panel, as one entry of the
 *   stack, so `]` reopens all of them.
 *
 * Pinned panels are never touched. The keys do nothing while the reader types, with a modifier
 * held, or when a control consumes the key. An Escape that closes a popover, or that leaves
 * panel find mode (`panelFindMode.ts`), does not count toward a double Escape. `useColumns`'s
 * `reopenable` makes the closes; `panes/columnHistory.ts` keeps the stack, which any other change
 * to the panels empties.
 */

import { useEffect } from 'react'
import { isEditableTarget } from '../lib/keyboard'
import type { ColumnsState } from './useColumns'

/** How soon a second Escape must follow the first to close every browsing panel, in ms. */
export const DOUBLE_ESCAPE_MS = 500

/** Bind the panel keys while mounted. `reopenable` is `useColumns`'s, of fixed identity. */
export function usePanelKeys(reopenable: ColumnsState['reopenable']): void {
  useEffect(() => {
    /** When the last Escape that could start a double Escape was pressed. */
    let lastEscape = -Infinity
    /** `lastEscape` as the key being handled found it. */
    let previousEscape = -Infinity
    // Every key ends the sequence, including one a control stops from bubbling: this capture
    // listener runs before any control. Only the bubble handler can accept an Escape into the
    // sequence or act on the panels.
    const observe = () => {
      previousEscape = lastEscape
      lastEscape = -Infinity
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey
        || event.isComposing || isEditableTarget(event.target)) return
      if (event.key === '[') reopenable.closeLast()
      else if (event.key === ']') reopenable.reopen()
      else if (event.key === 'Escape') {
        if (Date.now() - previousEscape > DOUBLE_ESCAPE_MS) {
          lastEscape = Date.now()
          return
        }
        reopenable.closeAll()
      } else return
      event.preventDefault()
    }
    window.addEventListener('keydown', observe, true)
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('keydown', observe, true)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [reopenable])
}
