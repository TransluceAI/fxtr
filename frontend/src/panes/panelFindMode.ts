/**
 * Panel find mode: the browser's own find (Cmd+F) searches only the active panel. The viewer
 * draws no search UI.
 *
 * The browser's find skips content that has the `inert` attribute. No browser API limits find to
 * a part of a page. So, in panel find mode, the viewer makes everything beside the active panel's
 * path to `<body>` inert: the other panels, the trace, the rail, and the header. What mounts
 * inside those stays inert. A menu, popover, or dialog that mounts into `<body>` later is not made
 * inert, because the active panel opens it and the reader must be able to use it.
 *
 * An inert element cannot be scrolled, hovered over, clicked, or selected. So panel find mode is
 * temporary:
 *
 * - The viewer enters it on a browser find shortcut (`isBrowserFindShortcut`) when a panel is
 *   active (`ColumnsState.activePanelId`), unless the reader types in a field outside the panels.
 *   The viewer does not prevent the key, so the browser then opens its find bar. If the active
 *   panel is collapsed, the viewer expands it first. That is a change to the panels, so `]` can no
 *   longer reopen what `[` closed before it (`columnHistory.ts`).
 * - The viewer leaves it on a pointer down or a wheel outside the panel, on an Escape in the page
 *   that no control used, when another panel becomes active, and when panels open, close, or move.
 *   A pointer down outside the panel only leaves the mode: it does not also clear the active panel.
 *
 * The page cannot tell when the browser's find bar opens or closes. So closing the find bar does
 * not leave panel find mode.
 *
 * Collapsed content stays findable where it is in the DOM: the browser opens a closed `<details>`
 * on a match, and an element with `hidden="until-found"` (the data tree's collapsed branches).
 */

import { useEffect, useRef } from 'react'
import { hasPrimaryModifier, isEditableTarget } from '../lib/keyboard'
import { findPanel, type Columns } from './columns'
import type { ColumnsState } from './useColumns'

/** The attribute on each element that panel find mode made inert. The dim style selects it
 *  (`styles/views.css`). */
export const PANEL_FIND_INERT = 'data-panel-find-inert'

/**
 * Whether `event` is a browser find shortcut: Cmd+F (open find), Cmd+G (next match), or
 * Cmd+Shift+G (previous match). Ctrl takes the place of Cmd on platforms other than macOS. The
 * browser owns these shortcuts. Escape is not one of them.
 */
export function isBrowserFindShortcut(event: KeyboardEvent): boolean {
  if (!hasPrimaryModifier(event) || event.altKey) return false
  const key = event.key.toLowerCase()
  return (key === 'f' && !event.shiftKey) || key === 'g'
}

/**
 * Make every element beside the path from `panel` up to `<body>` inert, so the browser's find
 * searches only `panel`. An element that mounts beside the path later is not made inert: it is a
 * menu or a dialog that the panel opened into `<body>`.
 *
 * This function marks each element it makes inert with `PANEL_FIND_INERT`. An element that is
 * already inert is not marked, and leaving does not change it.
 *
 * Args:
 *   panel: The element of the panel to search. It and its ancestors stay as they are.
 *
 * Returns:
 *   The function that leaves panel find mode. It removes `inert` and the mark from each element
 *   that this call marked. A second call does nothing.
 */
export function enterPanelFindMode(panel: Element): () => void {
  // The walk touches one row of siblings for each ancestor of the panel, not the panel's content.
  const marked: HTMLElement[] = []
  const path = new Set<Element>()
  const mark = (element: Element) => {
    if (!(element instanceof HTMLElement) || element.hasAttribute('inert') || path.has(element)) return
    element.setAttribute('inert', '')
    element.setAttribute(PANEL_FIND_INERT, '')
    marked.push(element)
  }
  const ancestors: Element[] = []
  for (let child: Element = panel; child.parentElement !== null && child !== document.body; child = child.parentElement) {
    path.add(child)
    ancestors.push(child.parentElement)
  }
  for (const ancestor of ancestors) for (const child of ancestor.children) mark(child)

  let left = false
  return () => {
    if (left) return
    left = true
    for (const element of marked) {
      element.removeAttribute('inert')
      element.removeAttribute(PANEL_FIND_INERT)
    }
  }
}

/** The panels' layout, as one string: which panels are in which column, in order. A panel that
 *  is collapsed or expanded keeps its layout. */
function layoutKey(columns: Columns): string {
  return columns.map((column) => `${column.id}:${column.panels.map((panel) => panel.id).join(',')}`).join('|')
}

/** The element of panel `panelId`: its slot in the columns (`ColumnsView`). */
function panelElement(panelId: string): Element | null {
  for (const element of document.querySelectorAll('[data-panel-id]')) if (element.getAttribute('data-panel-id') === panelId) return element
  return null
}

/**
 * Whether `target` is inside a panel of `columns`. Other elements also have `data-panel-id`
 * (`react-resizable-panels` sets it on the trace's and the detail view's areas), so an element
 * counts only when its id is a panel's.
 */
function inPanel(target: EventTarget | null, columns: Columns): boolean {
  for (let element = target instanceof Element ? target.closest('[data-panel-id]') : null; element !== null;
    element = element.parentElement?.closest('[data-panel-id]') ?? null) {
    if (findPanel(columns, element.getAttribute('data-panel-id')!)) return true
  }
  return false
}

/**
 * Scope the browser's own find (Cmd+F) to the active panel. This hook draws no search UI. It also
 * clears the active panel when the reader presses a pointer outside every panel.
 *
 * Args:
 *   columns: The detail view's panels (`useColumns`).
 */
export function usePanelFindMode(columns: ColumnsState): void {
  const { activePanelId, toggleCollapsed } = columns
  const latestColumns = useRef(columns.columns)
  latestColumns.current = columns.columns
  /** The panel in panel find mode, and the function that leaves the mode; null outside it. */
  const mode = useRef<{ panelId: string; element: Element; leave: () => void } | null>(null)

  useEffect(() => {
    const leave = () => {
      mode.current?.leave()
      mode.current = null
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (!isBrowserFindShortcut(event)) return
      // Typing in a field outside the panels (the job search, say): the browser's find is the page's.
      if (isEditableTarget(event.target) && !inPanel(event.target, latestColumns.current)) return
      const panelId = activePanelId.get()
      if (panelId === null) return
      const element = panelElement(panelId)
      if (element === null) return
      if (findPanel(latestColumns.current, panelId)?.collapsed) toggleCollapsed(panelId)
      leave()
      // Synchronously, so the browser opens its find bar over the page with only the panel left.
      mode.current = { panelId, element, leave: enterPanelFindMode(element) }
    }
    // An Escape that a control did not use leaves panel find mode. The listener is on the window,
    // in the bubble phase, so a control's listener on the document (`useDismiss`) runs first.
    // `JobView` binds this hook before `usePanelKeys`, so this listener runs before the panel
    // keys' listener on the window, and the panel keys ignore the Escape it prevents.
    const onEscape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || mode.current === null) return
      leave()
      event.preventDefault()
    }
    // In panel find mode, a pointer or a wheel outside the panel only leaves the mode. An inert
    // element is not hit, so the event goes to what is under it: an ancestor of the panel, or the
    // page.
    const onPointerOrWheel = (event: Event) => {
      const target = event.target instanceof Node ? event.target : null
      if (mode.current !== null) {
        if (target === null || !mode.current.element.contains(target)) leave()
        return
      }
      if (event.type === 'pointerdown' && !inPanel(target, latestColumns.current)) {
        activePanelId.set(null)
      }
    }
    // Another panel became active, or the active panel closed.
    const onActive = () => {
      if (mode.current !== null && activePanelId.get() !== mode.current.panelId) leave()
    }
    const unsubscribe = activePanelId.subscribe(onActive)
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('keydown', onEscape)
    window.addEventListener('pointerdown', onPointerOrWheel, true)
    window.addEventListener('wheel', onPointerOrWheel, { capture: true, passive: true })
    return () => {
      leave()
      unsubscribe()
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('keydown', onEscape)
      window.removeEventListener('pointerdown', onPointerOrWheel, true)
      window.removeEventListener('wheel', onPointerOrWheel, true)
    }
  }, [activePanelId, toggleCollapsed])

  // Panels opened, closed, or moved: the path from the panel to `<body>` may have changed.
  const layout = layoutKey(columns.columns)
  useEffect(() => {
    mode.current?.leave()
    mode.current = null
  }, [layout])
}
