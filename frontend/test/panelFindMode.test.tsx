// @vitest-environment jsdom
import {cleanup, renderHook} from '@testing-library/react'
import {afterEach, expect, it} from 'vitest'
import {Store} from '../src/lib/store'
import type {Columns} from '../src/panes/columns'
import {enterPanelFindMode, PANEL_FIND_INERT, usePanelFindMode} from '../src/panes/panelFindMode'
import type {ColumnsState} from '../src/panes/useColumns'

afterEach(() => {
  cleanup()
  document.body.innerHTML = ''
})

/** A page like the viewer's: a rail, and two columns of panels, the first with two panels. */
function page() {
  document.body.innerHTML = `
    <aside id="rail" data-panel-id=":r1:"><input id="field"></aside>
    <main id="columns">
      <div id="column-a">
        <div id="slot-1" data-panel-id="p1"><button id="inside">x</button></div>
        <div id="gap"></div>
        <div id="slot-2" data-panel-id="p2"></div>
      </div>
      <div id="column-b" inert><div id="slot-3" data-panel-id="p3"></div></div>
    </main>
    <div id="portal"></div>`
  return (id: string) => document.getElementById(id)!
}

// Elements without an id (the container `renderHook` adds to <body>) are left out.
const ids = (selector: string) => [...document.querySelectorAll(selector)].map((element) => element.id).filter(Boolean).sort()
const inert = () => ids('[inert]')
const marked = () => ids(`[${PANEL_FIND_INERT}]`)

it('makes inert every element beside the path from the panel to <body>, and leaves restore only those', async () => {
  const byId = page()
  const leave = enterPanelFindMode(byId('slot-1'))
  // The panel and its ancestors stay; the column that was inert already is not marked.
  expect(marked()).toEqual(['gap', 'portal', 'rail', 'slot-2'])
  expect(inert()).toEqual(['column-b', 'gap', 'portal', 'rail', 'slot-2'])

  // A menu the panel opens into <body> while in panel find mode stays usable.
  const menu = document.body.appendChild(document.createElement('div'))
  menu.id = 'menu'
  await Promise.resolve()
  expect(menu.closest('[inert]')).toBeNull()

  leave()
  expect(marked()).toEqual([])
  expect(inert()).toEqual(['column-b'])
  leave()
  expect(inert()).toEqual(['column-b'])
})

function harness(active: string | null) {
  const activePanelId = new Store<string | null>(active)
  const panel = (id: string) => ({id}) as Columns[number]['panels'][number]
  const columns: Columns = [
    {id: 'c1', width: 400, panels: [panel('p1'), panel('p2')]},
    {id: 'c2', width: 400, panels: [panel('p3')]},
  ]
  const state = {activePanelId, toggleCollapsed: () => {}, columns} as unknown as ColumnsState
  return {state, activePanelId}
}

/** Ctrl+F, as jsdom is not an Apple platform, dispatched at `target`. */
function find(target: EventTarget = document.body) {
  const event = new KeyboardEvent('keydown', {key: 'f', ctrlKey: true, bubbles: true, cancelable: true})
  target.dispatchEvent(event)
  return event
}

function pointerDown(target: EventTarget) {
  target.dispatchEvent(new Event('pointerdown', {bubbles: true}))
}

it('enters panel find mode on Ctrl+F with an active panel, and leaves the key to the browser', () => {
  const byId = page()
  const {state} = harness('p1')
  renderHook(() => usePanelFindMode(state))
  expect(find().defaultPrevented).toBe(false)
  expect(marked()).toContain('slot-2')
  // A pointer down inside the panel stays in the mode; one outside leaves it.
  pointerDown(byId('inside'))
  expect(marked()).toContain('slot-2')
  pointerDown(byId('columns'))
  expect(marked()).toEqual([])
})

// The rail carries a `data-panel-id` of its own, as `react-resizable-panels` sets one on the
// viewer's areas: it is still outside every panel.
it('clears the active panel on a pointer down outside every panel', () => {
  const byId = page()
  const {state, activePanelId} = harness('p1')
  renderHook(() => usePanelFindMode(state))
  pointerDown(byId('inside'))
  expect(activePanelId.get()).toBe('p1')
  pointerDown(byId('rail'))
  expect(activePanelId.get()).toBe(null)
})
