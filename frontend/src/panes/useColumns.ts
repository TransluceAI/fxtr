/**
 * The detail view's columns as one piece of state, with the vocabulary the app around it needs:
 * following a link (from a panel or a root), hovering one (which lights where it would open),
 * dropping, moving, pinning, closing panels, their history, and what each panel resolves to.
 *
 * **Following a link** from a view (a panel, or a root) shows what it names, relative to the view's
 * address, at the params it adds to the view's (`own`):
 *
 * - a **plain click** browses. When the browsing panel right after the view in the sequence, or a
 *   pinned panel, already shows that, it is revealed. Else the browsing panel right after the view
 *   navigates there (remembering what it showed, for back). Else a browsing panel opens right after
 *   the view (before a pinned panel there), where the placement rules say.
 * - an **Alt-click** opens a pinned panel beside the view, in the sequence after the view's
 *   followers. A **drop** opens a panel where it was dropped: a browsing one right after the view
 *   when the view has no browsing panel after it yet, else a pinned one as an Alt-click does.
 *
 * A link followed from a root (the trace, the rail) is stored absolute: its location as it resolves
 * from the center's, and as its own params the level's keys (`Center.keys`) and what it adds to the
 * slice. So moving between levels changes what no panel shows, and the panels still follow the
 * slice.
 *
 * **Navigating** a panel (a click in the view before it, its view switcher, its own params, back and
 * forward) keeps the browsing panels following it when it stays on the same kind of thing
 * (`sameKind`: the same location, whatever its view and params), and they follow it there. When it
 * moves to another kind of thing they close, even where they would still resolve, and are kept with
 * what it showed, so going back to that brings them back (`columns.ts`'s `Visit`).
 *
 * A browsing panel showing a view declared within another (`parentViewOf`) names nothing unless the
 * panel before it shows that one, so it closes when that one switches away; only that view links to
 * it (`views/viewLink.ts`).
 *
 * A link whose address names nothing (no such view, page, or step) opens nothing, and a toast says
 * why (`lib/linkProblem.tsx`).
 *
 * **A panel showing an entity by its cid** uses every param it binds itself (what the link opening
 * it passed: a selector into a transcript, for its views), and passes none of them on: they are
 * about that one entity, so the panels following it inherit only what it inherited. A link from a
 * root to an entity binds no level keys, which an entity does not use.
 *
 * A pick inside a browsing panel that leaves out a binding it inherits pins it (`setBindings`).
 * After every change, the first browsing panel whose address names nothing any more (the panel
 * before it changed to something it cannot follow) closes, with its followers (`prune`); a pinned
 * one stays, saying why it shows nothing. A path through an entity reference can only be told from
 * the data: the panel's body reports one that names nothing (`namesNothing`), closing it the same
 * way.
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState } from 'react'
import { showLinkProblem } from '../lib/linkProblem'
import { Store, useStableCallback } from '../lib/store'
import {
  AddressError, addressTitle, formatRel, isKeyValue, relLocationFor, sameLocation, sameValue, type Address,
  type Location, type Params, type Rel,
} from './address'
import {
  RAIL,
  TRACE,
  allPanels,
  closePanels,
  findPanel,
  followersOf,
  historyStep,
  insertPanel,
  isRoot,
  movePanel,
  navigate,
  newPanelId,
  resizeColumn,
  sequence,
  pinPanel,
  reserveIds,
  stepHistory,
  toggleCollapsed,
  type Columns,
  type PanelInstance,
  type Placement,
  type Rebase,
  type Stored,
} from './columns'
import type { LinkTarget } from './drag'
import type { KeyValue } from '../types'
import { autoPlacement, type Decision, type Geometry } from './placement'
import { isPage, parentViewOf, relLocation, resolve, type Catalog, type Resolution } from './resolve'
import { columnHistory, type ColumnHistory } from './columnHistory'


/** Dim values the panels following a view show, on dims it does not bind. */
export type Selected = Readonly<Record<string, readonly KeyValue[]>>

/** What a panel (or a root) resolves to now. */
export interface PanelState {
  /** Its address as resolved (its default view written in), without params; null when its `rel`
   *  does not apply to the address of the panel before it. */
  address: Address | null
  resolution: Resolution
  /** Where each binding comes from: `own`, the id of the panel before it that binds it, or `SLICE`. */
  sources: Readonly<Record<string, string>>
}

/** A step a panel shows: where it is (its step path, and the field path into its invocations'
 *  records), and every binding the panel has. */
export interface ShownStep {
  location: Location & { root: 'step' }
  env: Params
}

export interface LinkState {
  /** The browsing panel right after the link's view shows what it names. */
  selected: boolean
  /** A panel shows what it names: that one, or a pinned one. */
  open: boolean
}

export interface ColumnsState {
  columns: Columns
  /** Follow a link from view `originId` (a panel, or a root): see the module's comment. `pin` opens
   *  a pinned panel, as an Alt-click does. */
  follow: (target: LinkTarget, originId: string, options?: { placement?: Placement; pin?: boolean }) => void
  /** Light where a link would open (null: nothing hovered). */
  hover: (target: LinkTarget | null, originId: string) => void
  /** Move a panel on screen; its place in the sequence stays. */
  move: (panelId: string, placement: Placement) => void
  /** Close a panel, and the panels following it. */
  close: (panelId: string) => void
  /** Pin a browsing panel where it is; the panels after it go on following it. */
  pin: (panelId: string) => void
  resizeColumn: (columnId: string, width: number) => void
  toggleCollapsed: (panelId: string) => void
  /** Step a panel through what it showed. */
  history: (panelId: string, direction: -1 | 1) => void
  /** Show another address in a panel (its view switched): a browsing one still relative to the
   *  panel before it where it can be (`relFor`). The panel's params stay. */
  setAddress: (panelId: string, address: Address) => void
  /** Set a panel's own params. */
  setOwn: (panelId: string, own: Params) => void
  /** Bind exactly `bindings` in a panel (a pick inside it). A browsing panel binds itself what
   *  differs from what it has; one leaving out a binding it inherits is pinned at `bindings`. */
  setBindings: (panelId: string, bindings: Params) => void
  /** The data a panel shows has no place at the path its address names, `text` as it resolved:
   *  close it, as `prune` would, if it browses and still resolves to `text`. */
  namesNothing: (panelId: string, text: string) => void
  /** The reader moves the trace to another level: close every browsing panel, and keep the pinned
   *  ones (`closeBrowsing`). It also forgets what the panel keys closed, which belongs to the
   *  level left. Back brings the panels back with the level. */
  leaveLevel: () => void
  /** The closes the panel keys make, which `reopen` undoes (`panes/panelKeys.ts`). `closeLast`
   *  closes the last browsing panel (`closeLastBrowsing`), and `closeAll` every browsing panel;
   *  each keeps the layout before it (`columnHistory.ts`). `reopen` restores the last layout kept.
   *  Any other change to the panels, and `leaveLevel`, forgets them. */
  reopenable: { closeLast: () => void; closeAll: () => void; reopen: () => void }
  reset: () => void
  /** Where the hovered or dragged link would land, read by the columns' overlay. */
  highlight: Store<Decision | null>
  /** The panel last opened or used by a link, which the columns scroll into view. */
  reveal: Store<{ panelId: string; seq: number } | null>
  /**
   * The active panel, or null for none. A browser find shortcut searches the active panel
   * (`panes/panelFindMode.ts`), and the panel draws a ring.
   *
   * A panel becomes active when the reader presses a pointer in it or moves keyboard focus into
   * it (`DetailPane`), and when a link opens it or shows something in it (`follow`). It goes back
   * to null when that panel closes, and when the reader presses a pointer outside every panel
   * (`usePanelFindMode`). In panel find mode, that pointer down only leaves the mode.
   *
   * It is not `reveal`, which is a one-time request to scroll a panel into view: the active panel
   * stays until a click or a link changes it. It is also not "selected" (`selectedBelowOf`,
   * `LinkState.selected`), which is about what the panels following a view show.
   */
  activePanelId: Store<string | null>
  /** Set by the columns' view while mounted: the layout's geometry as measured now. */
  geometry: React.MutableRefObject<(() => Geometry) | null>
  /** What a panel or root resolves to now. */
  stateOf: (id: string) => PanelState
  /** A panel's name in text (`addressTitle`; what it stores, when its address names
   *  nothing), or a root's (`trace`, `rail`). */
  nameOf: (id: string) => string
  /** Whether what a link from `originId` names is shown, and where. */
  linkState: (target: LinkTarget, originId: string) => LinkState
  /** What the panels following a view show on dims the view does not bind. */
  selectedBelowOf: (viewId: string) => Selected
  /** Whether a panel shows what the level at this step path returned. */
  showsReturnOf: (levelPath: readonly string[]) => boolean
  /** Whether a panel shows the node at this step path (in any view), which lights its card's panel
   *  button. */
  showsStep: (stepPath: readonly string[]) => boolean
  /** The renderers of its function a panel shows the node at this step path through, views declared
   *  within others left out: which light its card's views button. The same array until the panels
   *  change. */
  viewsShownOf: (stepPath: readonly string[]) => readonly string[]
  /** The step the first panel in sequence that shows one shows (the browsing panel the trace's
   *  links navigate, when it shows a step: it comes first); null when no panel shows a step (each
   *  shows an entity by its cid, a page, or the experiment). Where a view opening goes in the
   *  center when what it opens from does not say (`lib/urlState.ts`'s `impliedWorkflow` and
   *  `impliedCard`). */
  firstStep: ShownStep | null
  showsExperimentReadme: boolean
  anyOpen: boolean
  /** Panels from a link are still being checked (their levels loading): what is open is not yet
   *  what the link comes to, so it is not written anywhere (`JobView`'s URL). */
  checking: boolean
}

/** Before the columns have been laid out: a column as tall as the window, every panel empty. */
function fallbackGeometry(): Geometry {
  return { columnHeight: window.innerHeight, panelHeight: () => 0 }
}

/** The view a panel resolves against: the panel before it in the sequence (or the roots), with
 *  that one's state; null for a pinned panel. */
type Before = { id: string; state: PanelState } | null

/** What the center shows, which links from the trace start from: its address (the level's workflow
 *  through the trace, the flowchart, or a view of the workflow), and the keys of the workflows on
 *  the way to the level, which a link from a root binds itself. */
export interface Center {
  address: Address
  keys: Params
}

/** What every panel resolves to, in sequence, with the roots binding the slice. */
export function resolveColumns(columns: Columns, slice: Params, catalog: Catalog, center: Center): Map<string, PanelState> {
  const states = new Map<string, PanelState>()
  const root = { id: TRACE, state: rootState(TRACE, slice, center) }
  for (const panel of sequence(columns)) states.set(panel.id, resolveStored(panel, beforeOf(panel, states, root), catalog))
  return states
}

/** What `panel` resolves against: the panel before it, or `root` after the roots; null when pinned. */
function beforeOf(panel: PanelInstance, states: ReadonlyMap<string, PanelState>, root: NonNullable<Before>): Before {
  return panel.pinned ? null : panel.prevId === null ? root : { id: panel.prevId, state: states.get(panel.prevId)! }
}

/**
 * Whether a panel showing `from` that comes to show `to` stays on the same kind of thing, so the
 * browsing panels following it follow it there: the same location (whatever the view and the
 * params), or for two views of no location (pages, the experiment), the same view. An address naming
 * nothing is never the same kind as another.
 */
export function sameKind(from: Address | null, to: Address | null): boolean {
  if (from === null || to === null) return false
  if (from.location === null && to.location === null) return from.view === to.view
  return sameLocation(from.location, to.location)
}

/** What `stored` resolves to after `before`. A panel showing an entity by its cid passes on none of
 *  its own params. */
function resolveStored(stored: Stored, before: Before, catalog: Catalog): PanelState {
  // A cid panel's own params are its link's params for that entity's views (a selector): about
  // that one entity, so a panel following it, which shows something else, must not get them.
  const fixed = before !== null && before.state.address?.location?.root === 'entity'
  const inheritable = (name: string) => !fixed || before.state.sources[name] !== 'own'
  const env = before === null ? stored.own
    : { ...Object.fromEntries(Object.entries(before.state.resolution.env).filter(([name]) => inheritable(name))), ...stored.own }
  const inherited = before === null ? {}
    : Object.fromEntries(Object.entries(before.state.sources).flatMap(([name, source]) =>
      (inheritable(name) ? [[name, source === 'own' ? before.id : source]] : [])))
  const sources = { ...inherited, ...Object.fromEntries(Object.keys(stored.own).map((name) => [name, 'own'])) }
  let location: Location | null
  try {
    location = relLocation(stored.rel, before?.state.address?.location ?? null, catalog.registry)
  } catch (error) {
    if (!(error instanceof AddressError)) throw error
    return unresolved(stored, env, sources, error.message)
  }
  const resolution = resolve({ view: stored.rel.view, location }, env, catalog, Object.keys(stored.own))
  const parent = before === null ? null : parentViewOf(catalog.registry, resolution.address.view)
  if (parent !== null && before!.state.address?.view !== parent)
    return unresolved(stored, env, sources, `this is a view of ${parent}, and the panel before it does not show that`)
  // What the panel after it is relative to is what it resolved to: its default view written in.
  return { address: resolution.address, resolution, sources }
}

function unresolved(stored: Stored, env: Params, sources: Record<string, string>, problem: string): PanelState {
  return {
    address: null,
    resolution: {
      address: { view: null, location: null }, params: {}, text: formatRel(stored.rel), env, viewParams: {}, takes: [], target: null,
      problem, structural: true, loading: false,
    },
    sources,
  }
}

/** What a panel resolving to `state` stores once pinned: its address whole, and every binding it
 *  has (one showing an entity by its cid, which uses only its own, those alone). One whose address
 *  names nothing keeps the `rel` it stored. */
function pinnedOf(stored: Stored, state: PanelState): Stored {
  const rel: Rel = state.address === null ? stored.rel : { view: state.address.view, location: { kind: 'absolute', location: state.address.location } }
  return { rel, own: state.address?.location?.root === 'entity' ? state.resolution.params : state.resolution.env }
}

/** The params of `params` that `env` does not already bind to the same value. */
function added(params: Params, env: Params): Params {
  return Object.fromEntries(Object.entries(params).filter(([name, value]) => !sameValue(env[name], value)))
}


/** `address` relative to `parent` (the address of the panel before it): its view, and its location
 *  as near as it can be put (`relLocationFor`). */
export function relFor(address: Address, parent: Address | null): Rel {
  return { view: address.view, location: relLocationFor(address.location, parent?.location ?? null) }
}

/** `initial`: the layout to open with, a history entry's or a link's (`check`: a link's, its panels
 *  checked against what they name). */
export function useColumns(slice: Params, catalog: Catalog, center: Center, initial?: { columns: Columns; check: boolean }): ColumnsState {
  const [{ columns }, dispatch] = useReducer(columnHistory, initial?.columns ?? [], (columns): ColumnHistory => {
    reserveIds(columns)
    return { columns, closed: [] }
  })
  const setColumns = useCallback((change: (columns: Columns) => Columns) => dispatch({ type: 'change', change }), [])
  /** Panels opened from a link (`initial.check`), not yet checked against what they name: each
   *  browsing one naming nothing closes once it resolves, and a toast says why, as a followed
   *  link's would. */
  const unchecked = useRef<ReadonlySet<string>>(new Set(initial?.check ? allPanels(initial.columns).map((panel) => panel.id) : []))
  const [checking, setChecking] = useState(() => unchecked.current.size > 0)
  const [highlight] = useState(() => new Store<Decision | null>(null))
  const [reveal] = useState(() => new Store<{ panelId: string; seq: number } | null>(null))
  const [activePanelId] = useState(() => new Store<string | null>(null))
  // The active panel closed (its close button, the panel keys, a level change): none is active.
  useLayoutEffect(() => {
    const active = activePanelId.get()
    if (active !== null && !findPanel(columns, active)) activePanelId.set(null)
  }, [columns, activePanelId])
  const geometry = useRef<(() => Geometry) | null>(null)
  const measure = () => (geometry.current ?? fallbackGeometry)()

  type FollowOptions = { placement?: Placement; pin?: boolean }

  const stateIn = (states: ReadonlyMap<string, PanelState>, id: string): PanelState => {
    if (isRoot(id)) return rootState(id, slice, center)
    const state = states.get(id)
    if (!state) throw new Error(`no panel ${id}`)
    return state
  }

  /** What a link from `originId` resolves to, and what it stores there: relative to a panel, the
   *  params it adds to the panel's; from a root, absolute, binding the level's keys too. */
  const targetOf = (states: ReadonlyMap<string, PanelState>, target: LinkTarget, originId: string) => {
    const origin = stateIn(states, originId)
    const from = { id: originId, state: origin }
    if (!isRoot(originId)) {
      const stored: Stored = { rel: target.rel, own: added(target.params, origin.resolution.env) }
      return { stored, state: resolveStored(stored, from, catalog) }
    }
    let rel = target.rel
    try {
      rel = { view: rel.view, location: { kind: 'absolute', location: relLocation(rel, origin.address?.location ?? null, catalog.registry) } }
    } catch (error) {
      // Stored as it is, it resolves to the same problem, which the panel shows.
      if (!(error instanceof AddressError)) throw error
    }
    // A cid address uses every param the panel binds itself (`resolve`), so the level's keys,
    // which an entity does not use, would show as its params: a link to an entity binds none.
    const ofEntity = rel.location.kind === 'absolute' && rel.location.location?.root === 'entity'
    const own = added({ ...(ofEntity ? {} : center.keys), ...target.params }, origin.resolution.env)
    const stored: Stored = { rel, own }
    return { stored, state: resolveStored(stored, from, catalog) }
  }

  /** A browsing panel's address and bindings as it resolves in `states`, put relative to the panel
   *  `prevId` (null: the roots), as near as they can be put: what it stores to follow that one. */
  const rebase = (states: ReadonlyMap<string, PanelState>): Rebase => (panel, prevId) => {
    const before = stateIn(states, prevId ?? TRACE)
    const state = states.get(panel.id)!
    return {
      rel: state.address === null ? panel.rel : prevId === null ? absoluteRel(state.address) : relFor(state.address, before.address),
      own: added(state.resolution.env, before.resolution.env),
    }
  }

  /** Close the first browsing panel whose address names nothing, and its followers. */
  const prune = (current: Columns): Columns => {
    const states = resolveColumns(current, slice, catalog, center)
    const broken = sequence(current).find((panel) => !panel.pinned && states.get(panel.id)!.resolution.structural)
    return broken ? closePanels(current, new Set([broken.id])) : current
  }

  /** Where a plain click on `target` from `originId` goes: a panel already showing it, or else the
   *  browsing panel right after the view to navigate, if there is one. */
  const plainClick = (current: Columns, states: ReadonlyMap<string, PanelState>, state: PanelState, originId: string) => {
    const ordered = sequence(current)
    const next = followersOf(ordered, originId)[0]
    const text = state.resolution.text
    const showing = state.address === null ? undefined
      : [...(next ? [next] : []), ...ordered.filter((panel) => panel.pinned)].find((panel) => states.get(panel.id)!.resolution.text === text)
    return { ordered, showing, next }
  }

  /** Following `target` from `originId` in the layout `current`: the layout after, and the panel
   *  shown, navigated, or opened. */
  const applyFollow = (current: Columns, measured: Geometry, target: LinkTarget, originId: string,
    { placement, pin = false }: FollowOptions): { columns: Columns; panelId: string } => {
    const states = resolveColumns(current, slice, catalog, center)
    const { stored, state } = targetOf(states, target, originId)
    const viewId = isRoot(originId) ? null : originId
    const followers = followersOf(sequence(current), originId)
    // A drop browses when the view has no browsing panel after it yet.
    if (pin || (placement !== undefined && followers.length > 0)) {
      const prevId = followers.at(-1)?.id ?? viewId
      const panel: PanelInstance = { id: newPanelId(), prevId, pinned: true, ...pinnedOf(stored, state), back: [], forward: [] }
      const at = placement ?? autoPlacement(current, measured, viewId, state.address)
      return { columns: prune(insertPanel(current, at, panel)), panelId: panel.id }
    }
    const { showing, next } = plainClick(current, states, state, originId)
    if (placement === undefined) {
      if (showing) return { columns: current, panelId: showing.id }
      if (next) {
        const leaving = !sameKind(states.get(next.id)!.address, state.address)
        return { columns: prune(navigate(current, next.id, stored, leaving)), panelId: next.id }
      }
    }
    const panel: PanelInstance = { id: newPanelId(), prevId: viewId, pinned: false, ...stored, back: [], forward: [] }
    const at = placement ?? autoPlacement(current, measured, viewId, state.address)
    return { columns: prune(insertPanel(current, at, panel)), panelId: panel.id }
  }

  /** The panel the last follow opened or used, published to `reveal` and made the active panel
   *  once the layout holding it has rendered: the follow is worked out inside a state update,
   *  which must not set stores. A follow that uses a panel already open leaves the layout as it
   *  was, so `follows` counts the follows: it makes the effect run after each one. */
  const pendingReveal = useRef<{ panelId: string; seq: number } | null>(null)
  const [follows, setFollows] = useState(0)
  useLayoutEffect(() => {
    if (pendingReveal.current === null) return
    reveal.set(pendingReveal.current)
    activePanelId.set(pendingReveal.current.panelId)
    pendingReveal.current = null
  }, [columns, follows, reveal, activePanelId])

  const nextSeq = () => (reveal.get()?.seq ?? 0) + 1

  const follow = useStableCallback((target: LinkTarget, originId: string, options: FollowOptions = {}) => {
    highlight.set(null)
    // A link naming nothing opens nothing (it would only be closed again), and says why.
    const origin = isRoot(originId) || findPanel(columns, originId) ? originId : TRACE
    const { resolution } = targetOf(resolveColumns(columns, slice, catalog, center), target, origin).state
    if (resolution.structural) {
      showLinkProblem(resolution.text, resolution.problem!)
      return
    }
    const seq = nextSeq()
    const measured = measure()
    setColumns((current) => {
      const origin = isRoot(originId) || findPanel(current, originId) ? originId : TRACE
      const next = applyFollow(current, measured, target, origin, options)
      pendingReveal.current = { panelId: next.panelId, seq }
      return next.columns
    })
    setFollows((count) => count + 1)
  })

  /** Where a plain click on `target` from `originId` would land. */
  const decide = (current: Columns, measured: Geometry, target: LinkTarget, originId: string): Decision => {
    const states = resolveColumns(current, slice, catalog, center)
    const { state } = targetOf(states, target, originId)
    const { showing, next } = plainClick(current, states, state, originId)
    const existing = showing ?? next
    if (existing) return { kind: 'existing', panelId: existing.id }
    return autoPlacement(current, measured, isRoot(originId) ? null : originId, state.address)
  }

  const hover = useStableCallback((target: LinkTarget | null, originId: string) => {
    highlight.set(target ? decide(columns, measure(), target, originId) : null)
  })

  const update = (change: (current: Columns, states: Map<string, PanelState>) => Columns) =>
    setColumns((current) => prune(change(current, resolveColumns(current, slice, catalog, center))))

  const move = useStableCallback((panelId: string, placement: Placement) => {
    update((current, states) => movePanel(current, panelId, placement, rebase(states)))
    highlight.set(null)
  })
  const close = useStableCallback((panelId: string) => update((current) => closePanels(current, new Set([panelId]))))
  const pin = useStableCallback((panelId: string) =>
    update((current, states) => {
      const panel = findPanel(current, panelId)!
      return panel.pinned ? current : pinPanel(current, panelId, pinnedOf(panel, states.get(panelId)!))
    }))
  /** Whether `panel` moves to another kind of thing showing `to` (`sameKind`). */
  const leaves = (panel: PanelInstance, to: Stored, states: ReadonlyMap<string, PanelState>): boolean => {
    const before = beforeOf(panel, states, { id: TRACE, state: rootState(TRACE, slice, center) })
    return !sameKind(states.get(panel.id)!.address, resolveStored(to, before, catalog).address)
  }
  const history = useStableCallback((panelId: string, direction: -1 | 1) =>
    update((current, states) => {
      const panel = findPanel(current, panelId)!
      const to = historyStep(panel, direction)
      return to ? stepHistory(current, panelId, direction, leaves(panel, to, states)) : current
    }))
  const setAddress = useStableCallback((panelId: string, address: Address) =>
    update((current, states) => {
      const panel = findPanel(current, panelId)!
      const rel = panel.pinned || panel.prevId === null ? absoluteRel(address)
        : relFor(address, stateIn(states, panel.prevId).address)
      const to: Stored = { rel, own: panel.own }
      return navigate(current, panelId, to, leaves(panel, to, states))
    }))
  const setOwn = useStableCallback((panelId: string, own: Params) =>
    update((current) => navigate(current, panelId, { rel: findPanel(current, panelId)!.rel, own })))
  const setBindings = useStableCallback((panelId: string, bindings: Params) =>
    update((current, states) => {
      const panel = findPanel(current, panelId)!
      if (panel.pinned) return navigate(current, panelId, { rel: panel.rel, own: bindings })
      const state = states.get(panelId)!
      // A binding it inherits can only be left out by pinning it at `bindings`.
      const env = state.resolution.env
      if (Object.keys(env).some((name) => !Object.hasOwn(bindings, name) && !Object.hasOwn(panel.own, name)))
        return pinPanel(current, panelId, { ...pinnedOf(panel, state), own: bindings })
      const own: Record<string, Params[string]> = { ...panel.own }
      for (const name of new Set([...Object.keys(env), ...Object.keys(bindings)])) {
        if (sameValue(bindings[name], env[name])) continue
        if (Object.hasOwn(bindings, name)) own[name] = bindings[name]!
        else delete own[name]
      }
      return navigate(current, panelId, { rel: panel.rel, own })
    }))
  const namesNothing = useStableCallback((panelId: string, text: string) =>
    setColumns((current) => {
      const panel = findPanel(current, panelId)
      if (!panel || panel.pinned) return current
      const states = resolveColumns(current, slice, catalog, center)
      if (states.get(panelId)!.resolution.text !== text) return current
      return prune(closePanels(current, new Set([panelId])))
    }))
  const resize = useStableCallback((columnId: string, width: number) => setColumns((current) => resizeColumn(current, columnId, width)))
  const toggle = useStableCallback((panelId: string) => setColumns((current) => toggleCollapsed(current, panelId)))
  const leaveLevel = useCallback(() => dispatch({ type: 'leaveLevel' }), [])
  const reopenable = useMemo(() => ({
    closeLast: () => dispatch({ type: 'closeLast' }),
    closeAll: () => dispatch({ type: 'closeAll' }),
    reopen: () => dispatch({ type: 'reopen' }),
  }), [])
  const reset = useStableCallback(() => setColumns(() => []))

  // A panel from a link is checked once it resolves (no level it walks still loading): a browsing
  // one naming nothing closes, with its followers, and a toast says why.
  useEffect(() => {
    if (unchecked.current.size === 0) return
    const states = resolveColumns(columns, slice, catalog, center)
    const remaining = new Set<string>()
    let broken: PanelInstance | null = null
    for (const panel of sequence(columns)) {
      if (!unchecked.current.has(panel.id)) continue
      const { resolution } = states.get(panel.id)!
      // One closes at a time: the panels after it are checked again once they follow another.
      if (resolution.loading || (resolution.structural && !panel.pinned && broken !== null)) remaining.add(panel.id)
      else if (resolution.structural && !panel.pinned) broken = panel
    }
    unchecked.current = remaining
    // Done once nothing is left to check, whether or not a panel closes now (in the same render).
    if (remaining.size === 0) setChecking(false)
    if (broken === null) return
    const { resolution } = states.get(broken.id)!
    showLinkProblem(resolution.text, resolution.problem!)
    const closing = broken.id
    setColumns((current) => (findPanel(current, closing) ? closePanels(current, new Set([closing])) : current))
  }, [columns, slice, catalog, center])

  // What is derived from the panels alone is kept while only the columns' widths change, so
  // resizing a column does not re-render every link in the trace and the panels.
  const panelsOnly = useRef(columns)
  if (!samePanels(panelsOnly.current, columns)) panelsOnly.current = columns
  const structure = panelsOnly.current

  const derived = useMemo(() => {
    const states = resolveColumns(structure, slice, catalog, center)
    const panels = allPanels(structure)
    const ordered = sequence(structure)
    const pinned = panels.filter((panel) => panel.pinned)
    const stateOf = (id: string): PanelState => stateIn(states, id)
    const linkState = (target: LinkTarget, originId: string): LinkState => {
      if (!isRoot(originId) && !states.has(originId)) return CLOSED
      const { state } = targetOf(states, target, originId)
      if (state.address === null) return CLOSED
      const shows = (panel: PanelInstance) => states.get(panel.id)!.resolution.text === state.resolution.text
      const next = followersOf(ordered, originId)[0]
      const selected = next !== undefined && shows(next)
      return { selected, open: selected || pinned.some(shows) }
    }
    const selectedBelowOf = (viewId: string): Selected => {
      const env = stateOf(viewId).resolution.env
      const selected: Record<string, KeyValue[]> = {}
      for (const panel of followersOf(ordered, viewId)) {
        for (const [dim, value] of Object.entries(panel.own)) {
          // Only dims' values are picks a view shows among its own; a panel's other params (a
          // selector, any JSON) are not.
          if (Object.hasOwn(env, dim) || !isKeyValue(value)) continue
          const values = (selected[dim] ??= [])
          if (!values.includes(value)) values.push(value)
        }
      }
      return selected
    }
    const stepKey = (stepPath: readonly string[]) => stepPath.join('/')
    const shownSteps = new Set(panels.flatMap((panel) => {
      const target = states.get(panel.id)!.resolution.target
      return target?.kind === 'node' ? [stepKey([...target.levelPath, target.step.name])] : []
    }))
    const viewsShown = new Map<string, string[]>()
    for (const panel of panels) {
      const target = states.get(panel.id)!.resolution.target
      if (target?.kind !== 'node' || target.view.kind !== 'renderer' || parentViewOf(catalog.registry, target.view.id) !== null) continue
      const key = stepKey([...target.levelPath, target.step.name])
      const shown = viewsShown.get(key) ?? []
      if (!shown.includes(target.view.id)) shown.push(target.view.id)
      viewsShown.set(key, shown)
    }
    const showsReturnOf = (levelPath: readonly string[]) => panels.some((panel) => {
      const location = states.get(panel.id)!.address?.location
      return location?.root === 'step' && stepKey(location.steps) === stepKey(levelPath) && location.path[0] === 'output'
    })
    let firstStep: ShownStep | null = null
    for (const panel of ordered) {
      const state = states.get(panel.id)!
      const location = state.address?.location
      if (location?.root !== 'step') continue
      firstStep = { location, env: state.resolution.env }
      break
    }
    const nameOf = (id: string): string => {
      if (id === TRACE) return 'trace'
      if (id === RAIL) return 'rail'
      const address = stateOf(id).address
      if (address) return addressTitle(address, isPage(catalog.registry, address.view)).join(' › ')
      const panel = panels.find((candidate) => candidate.id === id)
      if (!panel) throw new Error(`no panel ${id}`)
      return formatRel(panel.rel, panel.own)
    }
    return {
      stateOf,
      nameOf,
      linkState,
      selectedBelowOf,
      showsReturnOf,
      showsStep: (stepPath: readonly string[]) => shownSteps.has(stepKey(stepPath)),
      viewsShownOf: (stepPath: readonly string[]) => viewsShown.get(stepKey(stepPath)) ?? NO_VIEWS,
      firstStep,
      showsExperimentReadme: panels.some((panel) => states.get(panel.id)!.resolution.target?.kind === 'experiment_readme'),
      anyOpen: panels.length > 0,
    }
  }, [structure, slice, catalog, center])

  return {
    columns, follow, hover, move, close, pin, resizeColumn: resize, toggleCollapsed: toggle, history,
    setAddress, setOwn, setBindings, namesNothing, leaveLevel, reopenable, reset, highlight, reveal, activePanelId, geometry, checking, ...derived,
  }
}

const NO_VIEWS: readonly string[] = []
const CLOSED: LinkState = { selected: false, open: false }

/** The source of a binding the level's slice makes. */
export const SLICE = 'slice'

/** A root's state: the trace at the center's address, the rail at none, both binding the slice. */
function rootState(id: string, slice: Params, center: Center): PanelState {
  const address = id === TRACE ? center.address : null
  return {
    address,
    resolution: {
      address: address ?? { view: null, location: null }, params: {}, text: '', env: slice, viewParams: {}, takes: [], target: null,
      problem: null, structural: false, loading: false,
    },
    sources: Object.fromEntries(Object.keys(slice).map((name) => [name, SLICE])),
  }
}

function absoluteRel(address: Address): Rel {
  return { view: address.view, location: { kind: 'absolute', location: address.location } }
}

/** Whether two layouts hold the same panels, in the same places, whatever their columns' widths. */
function samePanels(a: Columns, b: Columns): boolean {
  return a.length === b.length && a.every((column, index) => {
    const other = b[index]!.panels
    return column.panels.length === other.length && column.panels.every((panel, at) => panel === other[at])
  })
}
