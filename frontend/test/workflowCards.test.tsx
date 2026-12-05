// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { RegistryProvider, dispatchRegistry } from 'fxtr-view-shell-util'
import { defaultRenderers } from 'fxtr-view-default-renderers'
import type { GqlSpawn } from '../src/api/graphql'
import { Minimap, createViewportStore } from '../src/components/Minimap'
import { StepCard } from '../src/components/StepCard'
import { LevelStateContext } from '../src/lib/levelState'
import { OpenEntityContext } from '../src/lib/openEntity'
import { OpenLevelContext } from '../src/lib/openLevel'
import { buildLevel } from '../src/model/level'
import { base64Cbor, followed, inProgress, levelState, node, overviewOf, recordingOpener, spawn } from './fixtures'

let root: Root
let host: HTMLDivElement
let pointedAt: Element | null

/** A child workflow's spawn, its level named as the runner names it once the invocation has one. */
const workflowSpawn = (name: string, key: string[], state: string, pathname: string | null): GqlSpawn =>
  ({ ...spawn(name, key, state, state === 'completed' ? `cid-${name}-${key.join('/')}` : null), stepCacheKey: null, childPathname: pathname })

/** The root: an input of two seeds; `roll`, a step mapped over them; `inner`, a child workflow
 *  mapped over them, whose run at `a` completed and at `b` is queued; `multi`, a child workflow
 *  mapped over them whose runs produce rows over `n` too (two at `a`, one at `b`); and `once`, a
 *  child workflow called once. */
const spawns: GqlSpawn[] = [
  spawn('roll', ['a'], 'completed', 'cid-a'),
  spawn('roll', ['b'], 'completed', 'cid-b'),
  workflowSpawn('inner', ['a'], 'completed', 'root/inner[seed:"a"]'),
  workflowSpawn('inner', ['b'], 'queued', null),
  workflowSpawn('multi', ['a'], 'completed', 'root/multi[seed:"a"]'),
  workflowSpawn('multi', ['b'], 'completed', 'root/multi[seed:"b"]'),
  workflowSpawn('once', [], 'completed', 'root/once'),
]
const MULTI_TYPE = { dims: [['seed', 'str'], ['n', 'int']], schema: 'str' }
const multiRows = [['a', 0], ['a', 1], ['b', 0]]
const invocation = inProgress({
  nodes: [
    ...inProgress().nodes.slice(0, 2),
    node('inner', 'run_child_workflow', {
      params: { workflow_name: 'inner', map_over: ['seed'], replicas: {} },
      inputs: [{ label: 'seed', identity: 'in' }],
      type: { dims: [['seed', 'str']], schema: 'str' },
    }),
    node('multi', 'run_child_workflow', {
      params: { workflow_name: 'multi', map_over: ['seed'], replicas: {} },
      inputs: [{ label: 'seed', identity: 'in' }],
      type: MULTI_TYPE,
    }),
    node('once', 'run_child_workflow', { params: { workflow_name: 'once', map_over: [], replicas: {} } }),
  ],
  spawns,
})
const level = buildLevel('job', overviewOf(invocation)).steps
const stepNamed = (name: string) => level.find((step) => step.name === name)!

beforeEach(() => {
  pointedAt = null
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  Range.prototype.getBoundingClientRect = function (this: Range) { return { width: this.toString().length * 7 } as DOMRect }
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
    // Source docs: none here.
    if (!init?.body) return { ok: false, status: 404, statusText: 'Not Found', json: async () => ({}), text: async () => '' }
    const { query, variables } = JSON.parse(String(init.body))
    const ofNode = spawns.filter((item) => item.nodeIdentity === variables.nodeId)
    if (query.includes('invocationPage(')) {
      const items = ofNode.map((item) => ({ spawn: item, rowCount: item.state === 'completed' ? 1 : null,
        value: item.state === 'completed' ? base64Cbor(`made ${item.key.join('/')}`) : null }))
      return { ok: true, json: async () => ({ data: { invocationPage: { items, total: items.length, offset: 0 } } }) }
    }
    if (query.includes('outputPage')) {
      const rows = multiRows.map((key) => ({ key, value: base64Cbor(`made ${key.join('/')}`) }))
      return { ok: true, json: async () => ({ data: { outputPage: { type: MULTI_TYPE, rows, total: rows.length, offset: 0, hasMore: false } } }) }
    }
    if (query.includes('r0: runPage')) {
      // The invocation behind each row, by its selection.
      const answers = Object.fromEntries(Object.entries(variables).filter(([name]) => /^s\d+$/.test(name)).map(([name, selection]) =>
        [`r${name.slice(1)}`, { items: ofNode.filter((item) => item.key[0] === (selection as { seed: string }).seed) }]))
      return { ok: true, json: async () => ({ data: answers }) }
    }
    if (query.includes('runPage(')) {
      return { ok: true, json: async () => ({ data: { runPage: { items: ofNode.slice(0, 1), total: ofNode.length, offset: 0, next: null } } }) }
    }
    return { ok: true, json: async () => ({ data: { keyPage: { items: [], total: 2, offset: 0, next: null } } }) }
  }))
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  delete (Range.prototype as Partial<Range>).getBoundingClientRect
})

/** The cards of `names`, in the job view's contexts: every level opened, and every link followed,
 *  recorded. `renderers` are the project's own, beside the default ones. */
async function renderCards(names: string[], renderers: Parameters<typeof dispatchRegistry>[0] = []) {
  const opened: string[] = []
  const { opener, follows } = recordingOpener()
  const steps = new Map(level.map((step) => [step.id, step]))
  await act(async () => root.render(
    <RegistryProvider registry={dispatchRegistry([...defaultRenderers, ...renderers])}>
      <LevelStateContext.Provider value={levelState()}>
        <OpenEntityContext.Provider value={opener}>
          <OpenLevelContext.Provider value={{ open: (pathname) => { opened.push(pathname) }, shown: 'root' }}>
            {names.map((name) => (
              <StepCard key={name} step={stepNamed(name)} steps={steps} viewsShown={[]} onActivate={() => {}} onSelectStep={() => {}} />
            ))}
          </OpenLevelContext.Provider>
        </OpenEntityContext.Provider>
      </LevelStateContext.Provider>
    </RegistryProvider>,
  ))
  // The card's queries settle.
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)) })
  return { opened, follows }
}

const cardOf = (name: string) => [...host.querySelectorAll('article')].find((card) =>
  card.querySelector('[data-card-head]')?.textContent?.includes(name))!
const headOf = (name: string) => cardOf(name).querySelector('[data-card-head]')!
const rowOf = (card: Element, text: string) => [...card.querySelectorAll('tbody tr')].find((row) => row.textContent?.includes(text))!
/** The pointer onto `target` (from outside the table, or from another cell), or out of the table. */
function pointAt(target: Element) {
  if (target === pointedAt) return
  for (const type of ['pointerout', 'mouseout'])
    pointedAt?.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, relatedTarget: target }))
  for (const type of ['pointerover', 'mouseover'])
    target.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, relatedTarget: pointedAt }))
  pointedAt = target
}
function pointAway(from: Element) {
  for (const type of ['pointerout', 'mouseout'])
    from.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, relatedTarget: document.body }))
  pointedAt = null
}
/** The row buttons' hover cards open on the page (they are portalled out of the table). */
const levelCards = () => [...document.querySelectorAll('[class*="levelCard"]:not([class*="levelCard"] *)')].map((card) => card.textContent)
const traceButton = (card: Element, value: string) =>
  rowOf(card, value).querySelector<HTMLButtonElement>('button[aria-label^="Open the workflow trace"]')!
const litRows = (card: Element) => [...card.querySelectorAll('tbody tr:has(button[data-level-lit])')]
  .map((row) => row.textContent?.match(/made \S+/)?.[0])

it("leads a mapped workflow's rows with a button showing each invocation's level, apart from opening its panel", async () => {
  const { opened, follows } = await renderCards(['roll', 'inner'])
  const inner = cardOf('inner')
  const open = (key: string) => rowOf(inner, key).querySelector<HTMLButtonElement>(`button[aria-label="Open the workflow trace of inner at ${key}"]`)!
  expect(open('a').disabled).toBe(false)
  // Pointed at, a row's card opens at once, naming what the button opens; one row from the
  // invocation needs nothing more.
  await act(async () => pointAt(open('a')))
  expect(levelCards()).toEqual(['Open workflow trace'])
  await act(async () => pointAway(open('a')))
  expect(levelCards()).toEqual([])
  await act(async () => open('a').click())
  expect(opened).toEqual(['root/inner[seed:"a"]'])
  // The button opens the level alone: the row's own click (its panel) does not follow.
  expect(follows).toEqual([])
  // A queued invocation has no level yet: its cell, pointed at, says so.
  expect(open('b').disabled).toBe(true)
  await act(async () => pointAt(open('b').closest('td')!))
  expect(levelCards()).toEqual(['Workflow not started yet'])
  await act(async () => pointAway(open('b')))
  // Clicking the rest of the row opens the invocation's panel; double-clicking it shows its level too.
  await act(async () => rowOf(inner, 'a').dispatchEvent(new MouseEvent('click', { bubbles: true })))
  expect(follows.map(followed)).toEqual(['invocation(/inner, seed=a)'])
  await act(async () => rowOf(inner, 'a').dispatchEvent(new MouseEvent('dblclick', { bubbles: true })))
  expect(opened).toEqual(['root/inner[seed:"a"]', 'root/inner[seed:"a"]'])
  // The column is fixed before the key column; the others are sized from their own cells: the
  // states' ('completed', 9 characters) and the values' ('made a').
  expect([...inner.querySelectorAll('col')].map((col) => col.style.width)).toEqual(['30px', '100px', `${9 * 7 + 26}px`, `${6 * 7 + 26}px`, '', '24px'])
  // A step's rows have no such column.
  expect(cardOf('roll').querySelector('tbody tr')).not.toBeNull()
  expect(cardOf('roll').querySelector('button[aria-label^="Open the workflow trace"]')).toBeNull()
  expect(cardOf('roll').querySelectorAll('col')).toHaveLength(5)
})

it("raises the buttons of the rows one invocation produced while a row's leading cell is pointed at, and counts them in its card", async () => {
  const { opened } = await renderCards(['multi'])
  const multi = cardOf('multi')
  const button = (value: string) => traceButton(multi, value)
  const lit = () => litRows(multi)
  // The table lists the rows the invocations produced, each with its invocation's button.
  expect(lit()).toEqual([])
  await act(async () => pointAt(button('made a/1')))
  expect(lit()).toEqual(['made a/0', 'made a/1'])
  expect(levelCards()).toEqual(['Open workflow trace2 rows on this page come from this invocation.'])
  // Down the column, cell to cell (anywhere in a cell, not only on its button), the light moves
  // with the pointer and never goes out between rows.
  await act(async () => pointAt(button('made a/0').closest('td')!))
  // Radix must not close the preview after the pointer leaves the button for its cell's padding.
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)) })
  expect(levelCards()).toEqual(['Open workflow trace2 rows on this page come from this invocation.'])
  expect(lit()).toEqual(['made a/0', 'made a/1'])
  await act(async () => pointAt(button('made b/0').closest('td')!))
  expect(lit()).toEqual(['made b/0'])
  expect(levelCards()).toEqual(['Open workflow trace'])
  // Onto the rest of the row, or out of the table, it goes out.
  await act(async () => pointAt(rowOf(multi, 'made b/0').querySelectorAll('td')[1]!))
  expect(lit()).toEqual([])
  expect(levelCards()).toEqual([])
  await act(async () => pointAt(button('made a/0')))
  await act(async () => pointAway(button('made a/0')))
  expect(lit()).toEqual([])
  // Focus lights them too, for the keyboard.
  await act(async () => button('made b/0').focus())
  expect(lit()).toEqual(['made b/0'])
  expect(levelCards()).toEqual(['Open workflow trace'])
  await act(async () => button('made a/1').click())
  expect(opened).toEqual(['root/multi[seed:"a"]'])
  await act(async () => rowOf(multi, 'made b/0').dispatchEvent(new MouseEvent('dblclick', { bubbles: true })))
  expect(opened).toEqual(['root/multi[seed:"a"]', 'root/multi[seed:"b"]'])
})

it('keeps the focused preview when the pointer leaves, and restores it after hovering another invocation', async () => {
  await renderCards(['multi'])
  const multi = cardOf('multi')
  const a = traceButton(multi, 'made a/0')
  const b = traceButton(multi, 'made b/0')
  await act(async () => { pointAt(a); a.focus() })
  await act(async () => pointAway(a))
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)) })
  expect(document.activeElement).toBe(a)
  expect(levelCards()).toEqual(['Open workflow trace2 rows on this page come from this invocation.'])
  expect(litRows(multi)).toEqual(['made a/0', 'made a/1'])
  await act(async () => pointAt(b))
  expect(litRows(multi)).toEqual(['made b/0'])
  expect(levelCards()).toEqual(['Open workflow trace'])
  await act(async () => pointAway(b))
  expect(litRows(multi)).toEqual(['made a/0', 'made a/1'])
  expect(levelCards()).toEqual(['Open workflow trace2 rows on this page come from this invocation.'])
  await act(async () => a.blur())
  expect(levelCards()).toEqual([])
  expect(litRows(multi)).toEqual([])
})

it('keeps the hovered preview when another button loses focus', async () => {
  await renderCards(['multi'])
  const multi = cardOf('multi')
  const a = traceButton(multi, 'made a/0')
  const b = traceButton(multi, 'made b/0')
  await act(async () => a.focus())
  await act(async () => pointAt(b))
  await act(async () => a.blur())
  expect(levelCards()).toEqual(['Open workflow trace'])
  expect(litRows(multi)).toEqual(['made b/0'])
})

it.each(['hover', 'focus'] as const)('dismisses the %s preview with Escape until the next interaction', async (activation) => {
  await renderCards(['multi'])
  const multi = cardOf('multi')
  const button = traceButton(multi, 'made a/0')
  const enter = () => activation === 'hover' ? pointAt(button) : button.focus()
  const leave = () => activation === 'hover' ? pointAway(button) : button.blur()
  await act(async () => enter())
  expect(levelCards()).toHaveLength(1)
  await act(async () => button.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })))
  expect(levelCards()).toEqual([])
  // Moving from the button into the same cell does not undo dismissal or schedule a delayed close.
  if (activation === 'hover') await act(async () => pointAt(button.closest('td')!))
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 300)) })
  expect(levelCards()).toEqual([])
  await act(async () => leave())
  await act(async () => enter())
  expect(levelCards()).toHaveLength(1)
})

it('accepts outside-click dismissal without losing focus state', async () => {
  await renderCards(['multi'])
  const button = traceButton(cardOf('multi'), 'made a/0')
  await act(async () => button.focus())
  // Radix attaches the outside-pointer listener after the opening event.
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)) })
  await act(async () => document.body.dispatchEvent(new MouseEvent('pointerdown', { bubbles: true })))
  expect(document.activeElement).toBe(button)
  expect(levelCards()).toEqual([])
})

it('forgets hover and focus when the table rows are hidden', async () => {
  await renderCards(['multi'])
  const multi = cardOf('multi')
  const button = traceButton(multi, 'made a/0')
  await act(async () => { pointAt(button); button.focus() })
  await act(async () => multi.querySelector<HTMLButtonElement>('button[aria-label="Hide table"]')!.click())
  expect(levelCards()).toEqual([])
  await act(async () => multi.querySelector<HTMLButtonElement>('button[aria-label="Show table"]')!.click())
  expect(levelCards()).toEqual([])
  expect(litRows(multi)).toEqual([])
})

it('leads the row of a workflow called once with the button too, and puts none in its head', async () => {
  const { opened } = await renderCards(['once'])
  expect([...headOf('once').querySelectorAll('button')].map((element) => element.getAttribute('aria-label') ?? element.textContent))
    .not.toContain('Open workflow trace')
  const button = cardOf('once').querySelector<HTMLButtonElement>('tbody button[aria-label="Open the workflow trace of once"]')!
  expect(button.disabled).toBe(false)
  await act(async () => button.click())
  expect(opened).toEqual(['root/once'])
})

it("ends a step's and a workflow's minimap row in its kind icon, its name stopping short of it, and a source's in none", async () => {
  const source = level.find((step) => step.kind === 'source')!
  await act(async () => root.render(
    <Minimap rootLabel="root" trail={[]} depth={0} level={[source, stepNamed('roll'), stepNamed('inner')]} spotlight={null} focus={null}
      incoming={[]} hovering={false} geometry={new Map()} viewport={createViewportStore()} onShowLevel={() => {}}
      onHover={() => {}} onJump={() => {}} onOpenFlowchart={() => {}} />,
  ))
  expect(host.querySelectorAll('svg svg[class*="kindIcon"]')).toHaveLength(2)
  const names = [...host.querySelectorAll('text')]
  expect(names.map((name) => [name.textContent, name.getAttribute('clip-path') !== null]))
    .toEqual([[source.name, false], ['roll', true], ['inner', true]])
})

it('shows the breadcrumbs nested, keeping the levels below the one shown, faint', async () => {
  const shown: number[] = []
  const trail = [
    { pathname: 'root/inner[seed:"a"]', label: 'inner[a]' },
    { pathname: 'root/inner[seed:"a"]/deep', label: 'deep' },
  ]
  await act(async () => root.render(
    <Minimap rootLabel="root" trail={trail} depth={1} level={[stepNamed('roll')]} spotlight={null} focus={null}
      incoming={[]} hovering={false} geometry={new Map()} viewport={createViewportStore()}
      onShowLevel={(depth) => shown.push(depth)} onHover={() => {}} onJump={() => {}} onOpenFlowchart={() => {}} />,
  ))
  const crumbs = [...host.querySelectorAll<HTMLButtonElement>('nav[aria-label="Workflow path"] button')]
  expect(crumbs.map((crumb) => crumb.textContent)).toEqual(['root', 'inner[a]', 'deep'])
  // Each level inside another starts with the arrow of going inside, a step further in.
  expect(crumbs.map((crumb) => crumb.querySelector('[class*="crumbIcon"]') !== null)).toEqual([false, true, true])
  expect(crumbs.map((crumb) => crumb.style.getPropertyValue('--crumb-indent'))).toEqual(['0', '0', '1'])
  expect(crumbs.map((crumb) => crumb.getAttribute('aria-current'))).toEqual([null, 'location', null])
  expect(crumbs.map((crumb) => crumb.className.includes('isBelow'))).toEqual([false, false, true])
  // A double-click does nothing more than its clicks: no breadcrumb is dropped.
  await act(async () => crumbs[0]!.dispatchEvent(new MouseEvent('dblclick', { bubbles: true })))
  await act(async () => crumbs[2]!.click())
  expect(shown).toEqual([2])
})
