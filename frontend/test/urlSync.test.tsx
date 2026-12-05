// @vitest-environment jsdom
import { act, StrictMode, type ComponentProps } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
vi.mock('../src/api/live', async (original) => ({
  ...(await original<typeof import('../src/api/live')>()),
  useLivePolling: () => {},
}))
vi.mock('../src/components/LevelHeader', async (original) => {
  const { LevelHeader } = await original<typeof import('../src/components/LevelHeader')>()
  return { LevelHeader: (props: ComponentProps<typeof LevelHeader>) => {
    if (props.level.pathname === 'root/inner' && waitingHeader) throw waitingHeader
    return <LevelHeader {...props} />
  } }
})
import { InvocationPanel, declarePage, declareView, page, renderer } from 'fxtr-view'
import { dispatchRegistry } from 'fxtr-view-shell-util'
import { toast } from 'sonner'
import { App } from '../src/App'
import { connectViewerEvents, type EventSocket } from '../src/api/events'
import { parseUrlState, readSnapshot } from '../src/lib/urlState'
import { UrlWriter } from '../src/lib/urlWriter'
import { setAutoAdvance } from '../src/lib/autoAdvance'
import { inProgress, node, overviewOf, spawn } from './fixtures'

/** The root: an input of two seeds, a step mapped over them, and a child workflow mapped over them,
 *  whose run at seed `a` has one step, `judge`. */
const root = inProgress({
  state: 'completed',
  nodes: [
    ...inProgress().nodes.slice(0, 2),
    node('inner', 'run_child_workflow', {
      params: { workflow_name: 'inner', map_over: ['seed'], replicas: {} },
      inputs: [{ label: 'seed', identity: 'in' }],
      type: { dims: [['seed', 'str']], schema: 'str' },
    }),
  ],
  spawns: [spawn('roll', ['a'], 'completed', 'cid-a'), { ...spawn('inner', ['a'], 'completed', null), childPathname: 'root/inner[seed:"a"]' }],
})
const child = inProgress({
  pathname: 'root/inner[seed:"a"]',
  workflowName: 'inner',
  state: 'completed',
  nodes: [node('judge', 'run_step', { params: { step_name: 'judge', map_over: [], replicas: {} } })],
  spawns: [spawn('judge', [], 'completed', 'cid-j')],
})

/** The root level served: `root`, unless a test serves another. */
let rootLevel = root
let host: HTMLDivElement
let reactRoot: Root | undefined
let waitingHeader: Promise<void> | null = null

/** Delay a child before or after JobView renders, while its parent's row can open it. */
function delayChildWorkflow(at: 'overview' | 'header' = 'overview') {
  const run = { ...spawn('inner', [], 'completed', null), childPathname: 'root/inner' }
  rootLevel = inProgress({
    state: 'completed',
    nodes: [...root.nodes.slice(0, 2), node('inner', 'run_child_workflow', {
      params: { workflow_name: 'inner', map_over: [], replicas: {} },
    })],
    spawns: [run],
  })
  const original = globalThis.fetch
  let release = () => {}
  const ready = new Promise<void>(resolve => { release = resolve })
  if (at === 'header') waitingHeader = ready
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.body) {
      const { query, variables } = JSON.parse(String(init.body))
      if (query.includes('invocationPage(')) return {
        ok: true, json: async () => ({ data: { invocationPage: {
          items: [{ spawn: run, rowCount: 1, value: null }], total: 1, offset: 0,
        } } }),
      }
      if (query.includes('runPage(')) return {
        ok: true, json: async () => ({ data: { runPage: { items: [run], total: 1, offset: 0, next: null } } }),
      }
      if (query.includes('levelOverview') && variables.pathname === 'root/inner') {
        if (at === 'overview') await ready
        return { ok: true, json: async () => ({ data: {
          levelOverview: overviewOf({ ...child, pathname: 'root/inner' }),
        } }) }
      }
    }
    return original(url, init)
  }))
  Range.prototype.getBoundingClientRect = function () { return { width: this.toString().length * 7 } as DOMRect }
  return () => { waitingHeader = null; release() }
}

async function settle(ms = 400) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

async function render(hash: string, registry = dispatchRegistry([]), strict = false) {
  window.history.replaceState(null, '', `/${hash}`)
  const created = createRoot(host)
  reactRoot = created
  const app = <App views={{ registry, problem: null }} />
  await act(async () => created.render(strict ? <StrictMode>{app}</StrictMode> : app))
  await settle()
}

/** Back or forward as the browser does it: the entry changes, then `popstate`. */
async function traverse(entryState: unknown, hash: string) {
  window.history.replaceState(entryState, '', hash)
  await act(async () => window.dispatchEvent(new PopStateEvent('popstate', { state: entryState })))
  await settle()
}

const shown = () => parseUrlState(window.location.hash).state
/** Where the trace was scrolled to, each time (jsdom has no `scrollTo` of its own). */
let scrolls: number[]
/** The names on the cards of the level the trace shows. */
const cards = () => [...host.querySelectorAll('[data-card-head]')].map((head) => head.textContent ?? '')
/** The detail view's panels on screen, by id (the resizable workspace's panels have ids too). */
const panelIds = () => [...host.querySelectorAll('[data-panel-id^="panel-"]')].map((element) => element.getAttribute('data-panel-id'))

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  Element.prototype.animate ??= (() => ({ finished: Promise.resolve(), cancel() {}, onfinish: null })) as never
  // jsdom computes no padding, which the columns read the panels' heights against.
  const computed = window.getComputedStyle.bind(window)
  vi.stubGlobal('getComputedStyle', (element: Element) => new Proxy(computed(element), {
    get(style, key) {
      if (key === 'paddingTop' || key === 'paddingBottom') return '0px'
      const value = Reflect.get(style, key)
      return typeof value === 'function' ? value.bind(style) : value
    },
  }))
  vi.stubGlobal('CSS', { escape: (text: string) => text })
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
  if (!document.querySelector('link[rel="icon"]')) document.head.append(Object.assign(document.createElement('link'), { rel: 'icon' }))
  sessionStorage.clear()
  scrolls = []
  Element.prototype.scrollTo = function (this: Element, options?: ScrollToOptions | number) {
    if (typeof options === 'object') scrolls.push(options.top ?? 0)
  } as never
  vi.stubGlobal(
    'fetch',
    vi.fn(async (_url: string, init?: RequestInit) => {
      // Source, files, the experiment's readme: none here.
      if (!init?.body) return { ok: false, status: 404, statusText: 'Not Found', json: async () => ({}), text: async () => '' }
      const { query, variables } = JSON.parse(String(init.body))
      if (query.includes('levelOverview')) {
        const level = variables.pathname === 'root' ? rootLevel : variables.pathname === child.pathname ? child : null
        const overview = level && overviewOf(level, 'v1')
        if (overview && level === child && variables.jobId === 'job-code-link') overview.codeVersion = 'picked-child-code'
        return { ok: true, json: async () => ({ data: { levelOverview: overview } }) }
      }
      if (query.includes('jobSummar')) {
        const summary = (id: string) => ({ id, workflowName: `wf-${id}`, root: 'root', state: 'succeeded', failed: false, createdAt: '2026-10-06T00:00:00Z' })
        return { ok: true, json: async () => ({ data: query.includes('jobSummary(') ? { jobSummary: summary(variables.id) } : { jobSummaries: { items: [summary('job-a')], next: null } } }) }
      }
      return { ok: true, json: async () => ({ data: null, errors: [{ message: 'not served in this test' }] }) }
    }),
  )
  host = document.createElement('div')
  document.body.append(host)
  rootLevel = root
  waitingHeader = null
})

afterEach(async () => {
  await act(async () => toast.dismiss())
  if (reactRoot) await act(async () => reactRoot!.unmount())
  reactRoot = undefined
  host.remove()
  window.history.replaceState(null, '', '/')
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  delete (Range.prototype as Partial<Range>).getBoundingClientRect
  vi.useRealTimers()
})

it('opens a link at its level inside a mapped workflow, its slice and panels, and keeps it in the URL', async () => {
  const link = '#job=job-a&w=flowchart(/inner,seed=a)&slice=(seed=a)&p=table(/inner/judge,seed=a)&pin=(/roll)'
  window.history.replaceState(null, '', `/${link}`)
  const entries = window.history.length
  await render(link)
  await settle()
  // Opening a link is not a move: no entry, and the link as it was, with where its panels opened.
  expect(window.history.length).toBe(entries)
  expect(window.location.hash).toMatch(new RegExp(`^${link.replace(/[()|.*+?^$[\]{}\\]/g, '\\$&')}&layout=[0-9,|@]+$`))
  expect(shown().workflow?.address).toEqual({ view: 'flowchart', location: { root: 'step', steps: ['inner'], path: [] } })
  expect(shown().workflow?.keys).toEqual({ seed: 'a' })
  expect(shown().slice).toEqual({ seed: 'a' })
  expect(shown().panels.map((panel) => panel.pinned)).toEqual([false, true])
  expect(panelIds()).toHaveLength(2)
  // The flowchart of the run of inner at seed a: its one step.
  expect(host.textContent).toContain('judge')
})

it('opens the trace of a mapped workflow from a center-only link', async () => {
  await render('#job=job-a&w=trace(/inner,seed=a)')
  expect(shown().workflow?.keys).toEqual({ seed: 'a' })
  expect(cards().some((card) => card.includes('judge'))).toBe(true)
  expect(panelIds()).toHaveLength(0)
})

it('opens code at the link’s mapped workflow key when the viewer slice differs', async () => {
  await render('#job=job-code-link&slice=(seed=b)&p=code(/inner/judge,seed=a)')
  await settle()
  expect(readSnapshot(window.history.state, 'job-code-link')?.view.trail.at(-1)?.pathname).toBe(child.pathname)
  expect(shown().slice).toEqual({ seed: 'b' })
  const sourceRequests = vi.mocked(fetch).mock.calls.map(([url]) => String(url)).filter((url) => url.startsWith('/api/source/'))
  expect(sourceRequests).toContain('/api/source/judge?codeVersion=picked-child-code')
})

it('opens the requested trace in a running viewer and keeps its pinned panels', async () => {
  await render('#job=job-a&pin=(/roll)')
  const pinned = panelIds()[0]
  const socket: EventSocket = { onopen: null, onmessage: null, onclose: null, close() {} }
  const disconnect = connectViewerEvents('/api/events', () => socket)
  try {
    await act(async () => socket.onmessage?.(new MessageEvent('message', { data: JSON.stringify({
      type: 'job',
      jobId: 'job-a',
      workflowName: 'wf-job-a',
      resumed: false,
      fragment: 'job=job-a&w=trace(/inner,seed=a)&p=(/inner/judge,seed=a)',
    }) })))
    await settle()
    expect(readSnapshot(window.history.state, 'job-a')?.view.trail.at(-1)?.pathname).toBe(child.pathname)
    expect(cards().some((card) => card.includes('judge'))).toBe(true)
    expect(shown().panels.map((panel) => panel.pinned)).toEqual([true, true])
    expect(panelIds()).toContain(pinned)
  } finally {
    disconnect()
  }
})

it('applies a link naming no job to the newest, and names it', async () => {
  await render('#p=table(/roll)')
  expect(shown().job).toBe('job-a')
  expect(shown().panels).toHaveLength(1)
  expect(window.history.length).toBeGreaterThan(0)
})

it('closes a browsing panel from a link that names nothing once its level loads, and says why', async () => {
  await render('#job=job-a&p=(/nothing)&p=.output&pin=(/roll)')
  await settle()
  expect(shown().panels.map((panel) => panel.pinned)).toEqual([true])
  expect(panelIds()).toHaveLength(1)
  expect(document.body.textContent).toContain('this link opens nothing')
  expect(document.body.textContent).toContain('the run has no step nothing')
})

it('opens the panels of views of no location from a link: the experiment, and a page after another panel', async () => {
  // The viewer writes each with no location, as it writes a view at the same location as the one before.
  await render('#job=job-a&p=experiment_readme()')
  expect(panelIds()).toHaveLength(1)
  expect(document.body.textContent).not.toContain('this link opens nothing')
  expect(window.location.hash).toBe('#job=job-a&p=experiment_readme()&layout=0')
  await act(async () => reactRoot!.unmount())
  reactRoot = undefined
  const link = '#job=job-a&p=table(/roll)&p=test.dashboard()&pin=experiment_readme()'
  await render(link, dispatchRegistry([page(declarePage('test.dashboard'), () => null)]))
  await settle()
  expect(panelIds()).toHaveLength(3)
  expect(document.body.textContent).not.toContain('this link opens nothing')
  expect(window.location.hash.startsWith(`${link}&layout=`)).toBe(true)
})

it('writes again once a link whose only panel names nothing has closed it', async () => {
  await render('#job=job-a&p=(/nothing)')
  await settle()
  expect(panelIds()).toHaveLength(0)
  expect(window.location.hash).toBe('#job=job-a')
})

describe('a link to a card', () => {
  const button = (text: string) => [...host.querySelectorAll('button')].find((element) => element.textContent === text)!

  it('scrolls the trace to the card, at the root and inside a mapped workflow, and keeps it in the URL', async () => {
    await render('#job=job-a&card=roll')
    expect(scrolls).toHaveLength(1)
    expect(window.location.hash).toBe('#job=job-a&card=roll')
    await act(async () => reactRoot!.unmount())
    reactRoot = undefined
    scrolls = []
    await render('#job=job-a&w=trace(/inner,seed=a)&card=judge')
    await settle()
    expect(scrolls).toHaveLength(1)
    expect(shown().card).toBe('judge')
    expect(shown().workflow?.address.location).toEqual({ root: 'step', steps: ['inner'], path: [] })
  })

  it('scrolls to the return card, and selects the step returned in the flowchart', async () => {
    // The root returns roll's output: the return card has no table of its own.
    const attempt = root.attempts[0]!
    rootLevel = { ...root, resultCid: 'cid-a', attempts: [{ ...attempt, events: [...attempt.events, { kind: 'return', identity: 'roll' }] }] }
    // A job of its own: the live store keeps the levels other tests read.
    await render('#job=job-r&card=return')
    expect(scrolls).toHaveLength(1)
    expect(shown().card).toBe('return')
    await act(async () => reactRoot!.unmount())
    reactRoot = undefined
    await render('#job=job-r&w=flowchart(/)&card=return')
    await settle()
    expect(host.querySelector('[class*="flowchartCard"]')?.textContent).toContain('roll')
    expect(shown().card).toBe('return')
  })

  it('selects the card in the flowchart', async () => {
    await render('#job=job-a&w=flowchart(/)&card=inner')
    // The selected node's card, under the flowchart.
    expect(host.querySelector('[class*="flowchartCard"]')?.textContent).toContain('inner')
  })

  it('holds the card it scrolled to while the cards around it load', async () => {
    // The observers the page makes, so a resize can be reported to them.
    const observers: (() => void)[] = []
    vi.stubGlobal('ResizeObserver', class {
      constructor(callback: () => void) { observers.push(callback) }
      observe() {}
      unobserve() {}
      disconnect() {}
    })
    await render('#job=job-a&card=roll')
    expect(scrolls).toHaveLength(1)
    const moved = vi.spyOn(Element.prototype, 'scrollTop', 'set')
    // A card's table loads, changing its height: the trace is moved to put the card back at the
    // jump's margin (jsdom lays nothing out, so the card reads 46px above it).
    await act(async () => observers.forEach((resized) => resized()))
    expect(moved).toHaveBeenCalledWith(-46)
  })

  it('says a card the level does not have is not there, and leaves it out', async () => {
    await render('#job=job-a&card=nothing')
    expect(document.body.textContent).toContain('card=nothing: this level has no step nothing')
    expect(shown().card).toBeNull()
  })

  it('is dropped, and says why, when a renderer shows the level', async () => {
    const overview = declareView(InvocationPanel, 'sweep', 'test.Overview')
    await render('#job=job-a&w=test.Overview(/)&card=roll', dispatchRegistry([renderer(overview, () => null)]))
    expect(document.body.textContent).toContain('card=roll: the level is shown by test.Overview, which has no cards')
    expect(shown().card).toBeNull()
    expect(shown().workflow?.address.view).toBe('test.Overview')
  })

  it('is dropped when another level is shown', async () => {
    await render('#job=job-a&w=trace(/inner,seed=a)&card=judge')
    await settle()
    await act(async () => button('root').click())
    await settle()
    expect(shown().workflow).toBeNull()
    expect(shown().card).toBeNull()
  })
})

describe('a link that leaves out where the center is', () => {
  const toasts = () => document.body.textContent ?? ''

  it("shows the workflow its first panel's step is in, scrolled to that card, and writes neither", async () => {
    await render('#job=job-a&p=table(/inner/judge,seed=a)')
    await settle()
    // The run of inner at seed a, not the root.
    expect(cards()).toHaveLength(1)
    expect(cards()[0]).toContain('judge')
    expect(scrolls).toHaveLength(1)
    expect(window.location.hash).toBe('#job=job-a&p=table(/inner/judge,seed=a)&layout=0')
  })

  it('scrolls to the card of a step of the root', async () => {
    await render('#job=job-a&p=table(/roll)')
    expect(cards().some((card) => card.includes('roll'))).toBe(true)
    expect(scrolls).toHaveLength(1)
    expect(window.location.hash).toBe('#job=job-a&p=table(/roll)&layout=0')
  })

  it.each(['', '&w=trace(/)'])('infers the card after invalid leading panels close, with workflow %s', async (workflow) => {
    await render(`#job=job-a${workflow}&p=(/nothing)&p=.output&pin=table(/roll)`)
    await settle()
    expect(panelIds()).toHaveLength(1)
    expect(scrolls).toHaveLength(1)
    expect(window.location.hash).toBe('#job=job-a&pin=table(/roll)&layout=0')
  })

  it.each(['', '&card=judge'])('infers the workflow after invalid panels close and remaining panels load, with card %s', async (card) => {
    // A job of its own keeps the child level out of the live store's cache.
    const job = card ? 'job-pruned-named-card' : 'job-pruned-implied-card'
    let releaseChild!: () => void
    const childReady = new Promise<void>((resolve) => { releaseChild = resolve })
    const fetch = vi.mocked(window.fetch)
    const serve = fetch.getMockImplementation()!
    fetch.mockImplementation(async (...args) => {
      const body = args[1]?.body
      if (body) {
        const { query, variables } = JSON.parse(String(body))
        if (query.includes('levelOverview') && variables.pathname === child.pathname) await childReady
      }
      return serve(...args)
    })
    const link = `#job=${job}${card}&p=(/nothing)&pin=table(/inner/judge,seed=a)`
    await render(link)
    // The URL must keep the intended destination while its remaining panel is still loading.
    expect(window.location.hash).toBe(link)
    expect(scrolls).toHaveLength(0)
    await act(async () => releaseChild())
    await settle()
    expect(panelIds()).toHaveLength(1)
    expect(cards()).toHaveLength(1)
    expect(cards()[0]).toContain('judge')
    expect(scrolls).toHaveLength(1)
    expect(window.location.hash).toBe(`#job=${job}${card}&pin=table(/inner/judge,seed=a)&layout=0`)
    expect(toasts()).not.toContain('this level has no step judge')
    // A fresh opening from just the canonical URL reaches the same workflow and card.
    await traverse(null, window.location.hash)
    expect(cards()).toHaveLength(1)
    expect(cards()[0]).toContain('judge')
    expect(scrolls).toHaveLength(2)
    // Once opening is complete, navigating away does not infer the center again.
    const rootButton = [...host.querySelectorAll('button')].find((button) => button.textContent === 'root')!
    await act(async () => rootButton.click())
    await settle()
    expect(cards()).toHaveLength(3)
    expect(shown().workflow?.address.location).toEqual({ root: 'step', steps: [], path: [] })
    expect(scrolls).toHaveLength(2)
  })

  it('enters the workflows on the way at the keys the slice binds', async () => {
    await render('#job=job-a&slice=(seed=a)&p=table(/inner/judge)')
    await settle()
    expect(cards()).toHaveLength(1)
    expect(scrolls).toHaveLength(1)
    expect(shown().workflow).toBeNull()
  })

  it('keeps the workflow the link names, and goes to no card of another', async () => {
    await render('#job=job-a&w=trace(/)&p=table(/inner/judge,seed=a)')
    await settle()
    expect(cards().some((card) => card.includes('roll'))).toBe(true)
    expect(scrolls).toHaveLength(0)
    // Kept in the URL: left out, the link would show the run of inner.
    expect(window.location.hash).toBe('#job=job-a&w=trace(/)&p=table(/inner/judge,seed=a)&layout=0')
  })

  it("leaves out of the URL a workflow that is the one the panels are in", async () => {
    await render('#job=job-a&w=trace(/inner,seed=a)&p=table(/inner/judge,seed=a)')
    await settle()
    expect(cards()).toHaveLength(1)
    expect(scrolls).toHaveLength(1)
    expect(window.location.hash).toBe('#job=job-a&p=table(/inner/judge,seed=a)&layout=0')
  })

  it('stays at the root, saying nothing, when the workflow cannot be told', async () => {
    // No seed: the panel says to pick one, and which run of inner to show is not known.
    await render('#job=job-a&p=table(/inner/judge)')
    await settle()
    expect(cards().some((card) => card.includes('roll'))).toBe(true)
    expect(scrolls).toHaveLength(0)
    expect(toasts()).not.toContain('this link opens nothing')
    expect(shown().workflow?.address.location).toEqual({ root: 'step', steps: [], path: [] })
    expect(panelIds()).toHaveLength(1)
  })

  it('passes over the panels that show no step', async () => {
    // An entity by its cid is a step of no workflow.
    await render('#job=job-a&pin=tree(cid:bafy1)')
    expect(cards().some((card) => card.includes('roll'))).toBe(true)
    expect(scrolls).toHaveLength(0)
    expect(window.location.hash).toBe('#job=job-a&pin=tree(cid:bafy1)&layout=0')
    await act(async () => reactRoot!.unmount())
    reactRoot = undefined
    await render('#job=job-a&pin=tree(cid:bafy1)&pin=table(/inner/judge,seed=a)')
    await settle()
    expect(cards()).toHaveLength(1)
    expect(scrolls).toHaveLength(1)
    expect(shown().workflow).toBeNull()
    // Nor is the experiment, which the level's own location is not lent to.
    await act(async () => reactRoot!.unmount())
    reactRoot = undefined
    scrolls = []
    await render('#job=job-a&p=experiment_readme()&pin=table(/inner/judge,seed=a)')
    await settle()
    expect(panelIds()).toHaveLength(2)
    expect(cards()).toHaveLength(1)
    expect(scrolls).toHaveLength(1)
  })

  it('goes to the card the link names, not the one its panels are at', async () => {
    await render('#job=job-a&card=roll&p=table(/inner,seed=a)')
    expect(scrolls).toHaveLength(1)
    expect(shown().card).toBe('roll')
  })

  it('selects the step in the flowchart', async () => {
    await render('#job=job-a&w=flowchart(/)&p=table(/inner,seed=a)')
    expect(host.querySelector('[class*="flowchartCard"]')?.textContent).toContain('inner')
    expect(shown().card).toBeNull()
  })

  it('goes to the return card for a panel showing what the level returned', async () => {
    const attempt = root.attempts[0]!
    rootLevel = { ...root, resultCid: 'cid-a', attempts: [{ ...attempt, events: [...attempt.events, { kind: 'return', identity: 'roll' }] }] }
    await render('#job=job-o&p=(/.output)')
    expect(scrolls).toHaveLength(1)
    expect(shown().card).toBeNull()
  })

  it('goes to the card again when the entry is opened afresh, as a reload does', async () => {
    await render('#job=job-a&p=table(/inner/judge,seed=a)')
    await settle()
    expect(scrolls).toHaveLength(1)
    // The entry holds the view (its level among it), and no card.
    await traverse(window.history.state, window.location.hash)
    expect(cards()).toHaveLength(1)
    expect(scrolls).toHaveLength(2)
  })
})

it('checks a link opened twice in a row, as quick back and forward do', async () => {
  await render('#job=job-a')
  window.history.replaceState(null, '', '#job=job-a&p=(/nothing)&p=.output&pin=(/roll)')
  await act(async () => {
    window.dispatchEvent(new PopStateEvent('popstate'))
    await vi.advanceTimersByTimeAsync(400)
    window.dispatchEvent(new PopStateEvent('popstate'))
  })
  await settle()
  await settle()
  expect(shown().panels.map((panel) => panel.pinned)).toEqual([true])
  expect(panelIds()).toHaveLength(1)
})

it('applies a link naming no job to the newest, also when come to in an open tab', async () => {
  await render('#job=job-b')
  expect(shown().job).toBe('job-b')
  await traverse(null, '#p=table(/roll)')
  await settle()
  expect(shown().job).toBe('job-a')
  expect(shown().panels).toHaveLength(1)
  expect(panelIds()).toHaveLength(1)
})

it('goes back to another job, with what it showed, and forward again, without new entries', async () => {
  await render('#job=job-a&p=table(/roll)')
  // Another job, opened by a link in this tab: an entry after this one.
  window.history.pushState(null, '', '#job=job-b')
  await act(async () => window.dispatchEvent(new PopStateEvent('popstate')))
  await settle()
  expect(window.location.hash).toBe('#job=job-b')
  const length = window.history.length
  await act(async () => window.history.back())
  await settle()
  expect(window.location.hash).toBe('#job=job-a&p=table(/roll)&layout=0')
  expect(panelIds()).toHaveLength(1)
  await act(async () => window.history.forward())
  await settle()
  expect(window.location.hash).toBe('#job=job-b')
  expect(window.history.length).toBe(length)
})

it('opens a history entry afresh on back, its panels with their ids, without a new entry', async () => {
  await render('#job=job-a&p=table(/roll)')
  const first = { state: window.history.state, hash: window.location.hash, ids: panelIds() }
  expect(first.ids).toHaveLength(1)
  // Another entry: the page as a link opened later in the same tab names it.
  await traverse(null, '#job=job-a&p=table(/roll)&pin=(/inner,seed=b)')
  expect(panelIds()).toHaveLength(2)
  expect(panelIds()).not.toContain(first.ids[0])
  const length = window.history.length
  await traverse(first.state, first.hash)
  expect(panelIds()).toEqual(first.ids)
  expect(window.location.hash).toBe(first.hash)
  expect(window.history.length).toBe(length)
})

it('makes an entry for each level shown, which back and forward step through', async () => {
  await render('#job=job-a&w=(/inner,seed=a)')
  expect(cards()).toEqual([expect.stringContaining('judge')])
  const length = window.history.length
  const crumb = [...host.querySelectorAll('nav[aria-label="Workflow path"] button')].find((element) => element.textContent === 'root')!
  await act(async () => (crumb as HTMLButtonElement).click())
  await settle()
  expect(shown().workflow).toBeNull()
  expect(window.history.length).toBe(length + 1)
  await act(async () => window.history.back())
  await settle()
  expect(shown().workflow?.keys).toEqual({ seed: 'a' })
  expect(cards()).toEqual([expect.stringContaining('judge')])
  await act(async () => window.history.forward())
  await settle()
  expect(shown().workflow).toBeNull()
  expect(window.history.length).toBe(length + 1)
})

it('closes the browsing panels as the reader moves to another level, keeps the pinned ones, and brings them back on back', async () => {
  await render('#job=job-a&w=(/inner,seed=a)&p=table(/inner/judge,seed=a)&pin=(/roll)')
  expect(shown().panels.map((panel) => panel.pinned)).toEqual([false, true])
  const crumb = [...host.querySelectorAll('nav[aria-label="Workflow path"] button')].find((element) => element.textContent === 'root')!
  await act(async () => (crumb as HTMLButtonElement).click())
  await settle()
  expect(shown().workflow).toBeNull()
  expect(shown().panels.map((panel) => panel.pinned)).toEqual([true])
  expect(panelIds()).toHaveLength(1)
  await act(async () => window.history.back())
  await settle()
  // Back at inner's level (which the URL leaves out: its first panel is in it), with both panels.
  expect(cards()).toEqual([expect.stringContaining('judge')])
  expect(shown().panels.map((panel) => panel.pinned)).toEqual([false, true])
  expect(panelIds()).toHaveLength(2)
})

describe('a pending level move', () => {
  // Start at the end of history so a push cannot replace a previous test's forward entries.
  beforeEach(() => window.history.pushState(null, '', '/'))
  const press = async (key: string) => act(async () => {
    document.body.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }))
  })

  it.each([
    { at: 'overview', strict: false },
    { at: 'overview', strict: true },
    { at: 'header', strict: false },
    { at: 'header', strict: true },
  ] as const)('keeps panels and undo history when canceled while loading $at (strict: $strict)', async ({ at, strict }) => {
    const release = delayChildWorkflow(at)
    await render(`#job=cancel-level-${at}-${strict}&p=table(/roll)&p=table(/roll,seed=a)&pin=table(/roll,seed=b)`, dispatchRegistry([]), strict)
    const all = panelIds()
    expect(all).toHaveLength(3)
    await press('[')
    await settle()
    const before = { ids: panelIds(), hash: window.location.hash, length: window.history.length }
    expect(before.ids).toHaveLength(2)

    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="Open the workflow trace of inner"]')!.click())
    await settle()
    expect(panelIds()).toEqual(before.ids)
    await act(async () => host.querySelector<HTMLButtonElement>('nav[aria-label="Workflow path"] button')!.click())
    await act(async () => release())
    await settle()

    expect(cards()).toHaveLength(3)
    expect(panelIds()).toEqual(before.ids)
    expect(window.location.hash).toBe(before.hash)
    expect(window.history.length).toBe(before.length)
    await press(']')
    expect(panelIds()).toEqual(all)
  })

  it('closes panels only after loading, clears undo history, and preserves Back and Forward', async () => {
    const release = delayChildWorkflow()
    await render('#job=complete-level&p=table(/roll)&p=table(/roll,seed=a)&pin=table(/roll,seed=b)')
    await press('[')
    await settle()
    const before = { ids: panelIds(), hash: window.location.hash, length: window.history.length }
    expect(before.ids).toHaveLength(2)
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="Open the workflow trace of inner"]')!.click())
    await settle()
    expect(panelIds()).toEqual(before.ids)
    expect(window.location.hash).toBe(before.hash)

    await act(async () => release())
    await settle()
    expect(cards()).toEqual([expect.stringContaining('judge')])
    expect(panelIds()).toEqual([before.ids[1]])
    expect(window.history.length).toBe(before.length + 1)
    await press(']')
    expect(panelIds()).toEqual([before.ids[1]])
    await act(async () => window.history.back())
    await settle()
    expect(panelIds()).toEqual(before.ids)
    expect(window.location.hash).toBe(before.hash)
    await act(async () => window.history.forward())
    await settle()
    expect(cards()).toEqual([expect.stringContaining('judge')])
    expect(panelIds()).toEqual([before.ids[1]])
    expect(window.history.length).toBe(before.length + 1)
  })
})

describe('the URL writer', () => {
  const at = () => ({ hash: window.location.hash, state: window.history.state as unknown })
  // At the end of the history, whatever the tests before left after it, so a push adds an entry.
  beforeEach(() => window.history.pushState(null, '', '/'))

  it("makes no entries for what a job's view shows at one level: every change replaces the current one", async () => {
    window.history.replaceState(null, '', '/#job=a')
    const writer = new UrlWriter()
    const start = window.history.length
    for (const hash of ['#job=a&slice=(seed=a)', '#job=a&slice=(seed=a)&p=(/roll)', '#job=a&w=flowchart(/)&p=table(/roll)', '#job=a']) {
      writer.show('a', 'root', hash, { hash })
      await settle()
    }
    expect(window.history.length).toBe(start)
    expect(at()).toEqual({ hash: '#job=a', state: { hash: '#job=a' } })
  })

  it('makes one entry per level shown, once the entry has a level', async () => {
    window.history.replaceState(null, '', '/#job=a&w=(/inner,seed=a)')
    const writer = new UrlWriter()
    const start = window.history.length
    // The first write gives the entry its level: a link opened inside a workflow makes no entry.
    writer.show('a', 'root/inner[seed:"a"]', '#job=a&w=(/inner,seed=a)', 1)
    expect(window.history.length).toBe(start)
    writer.show('a', 'root', '#job=a', 2)
    expect(window.history.length).toBe(start + 1)
    expect(at()).toEqual({ hash: '#job=a', state: 2 })
    await settle()
    writer.show('a', 'root', '#job=a&slice=(seed=a)', 3)
    expect(window.history.length).toBe(start + 1)
    // An entry come to by back takes the level of the next write.
    writer.popped()
    writer.show('a', 'root/inner[seed:"a"]', '#job=a&w=(/inner,seed=a)', 4)
    expect(window.history.length).toBe(start + 1)
  })

  it('makes one entry per job switched to, whichever of the job and its view says so first', async () => {
    window.history.replaceState(null, '', '/#job=a')
    const writer = new UrlWriter()
    const start = window.history.length
    writer.showJob('b')
    writer.show('b', 'root', '#job=b&p=(/roll)', 'b')
    expect(window.history.length).toBe(start + 1)
    expect(at()).toEqual({ hash: '#job=b&p=(/roll)', state: 'b' })
    await settle()
    writer.show('c', 'root', '#job=c', 'c')
    writer.showJob('c')
    expect(window.history.length).toBe(start + 2)
    expect(at()).toEqual({ hash: '#job=c', state: 'c' })
  })

  it('writes the URL alone when the browser refuses the snapshot', () => {
    window.history.replaceState(null, '', '/#job=a')
    const writer = new UrlWriter()
    const replace = window.history.replaceState.bind(window.history)
    vi.spyOn(window.history, 'replaceState').mockImplementation((state, unused, url) => {
      if (state !== null) throw new DOMException('too large', 'DataCloneError')
      replace(state, unused, url)
    })
    writer.show('a', 'root', '#job=a&p=(/roll)', { huge: true })
    expect(at()).toEqual({ hash: '#job=a&p=(/roll)', state: null })
  })

  it("names the job shown in a link naming none, keeping the rest, without an entry", () => {
    window.history.replaceState('kept', '', '/#p=(/roll)')
    const writer = new UrlWriter()
    const start = window.history.length
    writer.showJob('a')
    expect(window.history.length).toBe(start)
    expect(at()).toEqual({ hash: '#job=a&p=(/roll)', state: 'kept' })
  })

  it("throttles replaces, writes the one waiting before a job's entry is pushed, and drops it on back", async () => {
    window.history.replaceState(null, '', '/#job=a')
    const writer = new UrlWriter()
    writer.show('a', 'root', '#job=a&w=flowchart(/)', 1)
    // A column dragged: changes many times a second replace at once, then once when it settles.
    const replace = vi.spyOn(window.history, 'replaceState')
    for (const width of [500, 510, 520, 530]) {
      writer.show('a', 'root', `#job=a&w=flowchart(/)&layout=0@${width}`, width)
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
    }
    expect(replace).toHaveBeenCalledTimes(0)
    await settle()
    expect(replace).toHaveBeenCalledTimes(1)
    expect(at()).toEqual({ hash: '#job=a&w=flowchart(/)&layout=0@530', state: 530 })
    // Another job: the entry left gets what waits first.
    writer.show('a', 'root', '#job=a&layout=0@540', 540)
    writer.show('a', 'root', '#job=a&layout=0@545', 545)
    writer.showJob('b')
    expect(at()).toEqual({ hash: '#job=b', state: null })
    window.history.back()
    await act(async () => { await vi.advanceTimersByTimeAsync(50) })
    expect(at()).toEqual({ hash: '#job=a&layout=0@545', state: 545 })
    // Back: what waits is of the entry left.
    writer.popped()
    await settle()
    writer.show('a', 'root', '#job=a&layout=0@550', 550)
    writer.show('a', 'root', '#job=a&layout=0@555', 555)
    writer.popped()
    await settle()
    expect(at().hash).toBe('#job=a&layout=0@550')
  })
})


describe('launches during navigation', () => {
  let socket: EventSocket
  let disconnect: () => void
  beforeEach(() => {
    setAutoAdvance(true)
    socket = { onopen: null, onmessage: null, onclose: null, close() {} }
    disconnect = connectViewerEvents('/api/events', () => socket)
  })
  afterEach(() => {
    disconnect()
    setAutoAdvance(true)
  })
  async function launch(jobId: string, fragment?: string) {
    await act(async () => socket.onmessage?.(new MessageEvent('message', {
      data: JSON.stringify({ type: 'job', jobId, workflowName: `wf-${jobId}`, resumed: false, fragment }),
    })))
    await settle()
  }
  function delaySummary(id: string) {
    const original = globalThis.fetch
    let release = () => {}
    const ready = new Promise<void>(resolve => { release = resolve })
    vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.body) {
        const { query, variables } = JSON.parse(String(init.body))
        if (query.includes('jobSummary(') && variables.id === id) await ready
      }
      return original(url, init)
    }))
    return release
  }

  it.each([false, true])('keeps flowchart mode across launches (first job delayed: %s)', async delayed => {
    await render('#job=flow-a&w=flowchart(/)')
    const release = delayed ? delaySummary('flow-b') : () => {}
    await launch('flow-b')
    if (delayed) expect(host.textContent).toContain('Opening the job')
    await launch('flow-c')
    expect(shown().job).toBe('flow-c')
    expect(shown().workflow?.address.view).toBe('flowchart')
    release()
    await settle()
    expect(shown().job).toBe('flow-c')
  })

  it('keeps a pending manual link to a child workflow when a new job is launched', async () => {
    await render('#job=manual-a')
    const release = delaySummary('manual-b')
    await traverse(null, '#job=manual-b&w=trace(/inner,seed=a)')
    expect(host.textContent).toContain('Opening the job')
    await launch('manual-c')
    expect(shown().job).toBe('manual-b')
    release()
    await settle()
    expect(cards().some(card => card.includes('judge'))).toBe(true)
    expect(shown().workflow?.keys).toEqual({ seed: 'a' })
  })

  it.each(['&pin=(/roll)', '&slice=(seed=a)', '&w=trace(/inner,seed=a)'])(
    'offers a launch without leaving a selected view: %s', async suffix => {
      await render(`#job=selected-a${suffix}`)
      await launch('selected-b')
      expect(shown().job).toBe('selected-a')
      expect(host.textContent).toContain('a new job was launched')
    },
  )

  it('protects a child workflow opened from the trace while its level loads', async () => {
    const release = delayChildWorkflow()
    await render('#job=trace-a')
    const open = host.querySelector<HTMLButtonElement>('button[aria-label="Open the workflow trace of inner"]')!
    expect(open).not.toBeNull()
    await act(async () => open.click())
    await settle()
    await launch('trace-b')
    expect(shown().job).toBe('trace-a')
    release()
    await settle()
    await settle()
    expect(cards().some(card => card.includes('judge'))).toBe(true)
  })

  it('stays on a custom root workflow view', async () => {
    const overview = declareView(InvocationPanel, 'sweep', 'test.Overview')
    await render('#job=custom-a&w=test.Overview(/)', dispatchRegistry([renderer(overview, () => null)]))
    await launch('custom-b')
    expect(shown().job).toBe('custom-a')
    expect(shown().workflow?.address.view).toBe('test.Overview')
  })

  it.each([false, true])('keeps explicit requests through loading (strict mode: %s)', async strict => {
    await render('#job=agent-a', dispatchRegistry([]), strict)
    const release = delaySummary('agent-b')
    await launch('agent-b', 'job=agent-b&w=trace(/inner,seed=a)&p=(/inner/judge,seed=a)')
    await launch('agent-c')
    release()
    await settle()
    await settle()
    expect(shown().job).toBe('agent-b')
    expect(cards().some(card => card.includes('judge'))).toBe(true)
    expect(shown().panels.map(panel => panel.pinned)).toEqual([true])
    expect(panelIds()).toHaveLength(1)
  })
})
