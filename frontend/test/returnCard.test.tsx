// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { CID } from 'multiformats/cid'
import { dispatchRegistry } from 'fxtr-view-shell-util'
import { defaultRenderers } from 'fxtr-view-default-renderers'
import { ReturnCard } from '../src/components/ReturnCard'
import { LevelStateContext } from '../src/lib/levelState'
import { OpenEntityContext } from '../src/lib/openEntity'
import { showLinkProblem } from '../src/lib/linkProblem'
import { nodeTarget } from '../src/lib/linkBase'
import { buildLevel } from '../src/model/level'
import { allPanels, TRACE } from '../src/panes/columns'
import { getDragPayload } from '../src/panes/drag'
import { useColumns, type ColumnsState } from '../src/panes/useColumns'
import { FrontendViewShellProvider } from '../src/views/FrontendViewShellProvider'
import type { ArrayTypeJson } from '../src/types'
import { base64Cbor, inProgress, levelState, node, overviewOf } from './fixtures'

vi.mock('../src/lib/linkProblem', () => ({ showLinkProblem: vi.fn() }))

let host: HTMLDivElement
let root: Root
let panes: ColumnsState
const cid = CID.parse('bafyreiedfb7stjd4nhphmzaleusrizanphvw2ybbfdrdlckg2gqdta7cbi')
const registry = dispatchRegistry(defaultRenderers)

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  Range.prototype.getBoundingClientRect = function () { return { width: this.toString().length * 7 } as DOMRect }
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
  vi.mocked(showLinkProblem).mockClear()
  delete (Range.prototype as Partial<Range>).getBoundingClientRect
})

it.each([false, true])('opens returned rows and cells at the workflow output (nested=%s)', async (nested) => {
  const levelPath = nested ? ['nested'] : []
  const slice: Record<string, string> = nested ? { model: 'm1' } : {}
  const type: ArrayTypeJson = { dims: [['selection', 'str'], ['seed', 'str']], schema: { struct: {
    answer: 'str', transcript: { id: 'test.Transcript' },
  } } }
  const overview = overviewOf(inProgress({ state: 'completed', resultCid: 'returned-array',
    pathname: nested ? 'root/nested[model:"m1"]' : 'root',
    nodes: [node('joined', 'stack', { type, params: { dim: 'selection' } }),
      node('real-source', 'source_array', { name: 'return', type, valueCid: 'source-array' })],
  }))
  const level = buildLevel('job', { ...overview, returnedNode: 'joined' })
  const parent = nested ? buildLevel('job', overviewOf(inProgress({ nodes: [node('nested', 'run_child_workflow', {
    type: { ...type, dims: [['model', 'str'], ...type.dims] }, params: { workflow_name: 'test.nested', map_over: ['model'] },
  })] }))) : level
  const shared = levelState({ levelPath, slice })
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init: { body: string }) => {
    const { query, variables } = JSON.parse(init.body)
    if (query.includes('entityMetas')) return { ok: true, json: async () => ({ data: {
      entityMetas: variables.cids.map((cid: string) => ({ cid, typeTag: 'test.Transcript' })),
    } }) }
    if (!query.includes('outputPage')) throw new Error(`unexpected query: ${query}`)
    return { ok: true, json: async () => ({ data: { outputPage: {
      type, rows: ['a', 'b'].map(seed => ({ key: ['full', seed], value: base64Cbor({ answer: `answer ${seed}`, transcript: cid }) })),
      offset: 0, total: 2, hasMore: false,
    } } }) }
  }))
  function Harness() {
    panes = useColumns(slice, { root: 'root', registry, level: pathname => ({ status: 'ready', level: pathname === 'root' ? parent : level }) },
      { address: { view: 'trace', location: { root: 'step', steps: levelPath, path: [] } }, keys: slice })
    return <LevelStateContext.Provider value={shared}>
      <OpenEntityContext.Provider value={{ originId: TRACE, viewId: null, relative: false,
        follow: (target, options) => panes.follow(target, TRACE, options), hover: () => {},
        linkState: target => panes.linkState(target, TRACE) }}>
        <ReturnCard level={level} steps={new Map()} valueShown={false} onSelectStep={() => {}} />
      </OpenEntityContext.Provider>
    </LevelStateContext.Provider>
  }
  await act(async () => root.render(<FrontendViewShellProvider registry={registry}><Harness /></FrontendViewShellProvider>))
  const row = (seed: string) => [...host.querySelectorAll<HTMLTableRowElement>('tbody tr')].find(row => row.textContent?.includes(`answer ${seed}`))!
  const shown = () => {
    const panels = allPanels(panes.columns)
    expect(panels).toHaveLength(1)
    return panes.stateOf(panels[0]!.id).resolution
  }
  for (const seed of ['a', 'b']) {
    await act(async () => row(seed).click())
    expect(shown()).toMatchObject({ problem: null, params: { ...slice, selection: 'full', seed },
      address: { location: { root: 'step', steps: levelPath, path: ['output'] } }, target: { kind: 'value' } })
    expect(row(seed).hasAttribute('data-selected')).toBe(true)
  }
  // Dragging a row carries the same destination as clicking it.
  const data = new Map<string, string>()
  const dataTransfer = { types: [] as string[], effectAllowed: 'none',
    setData(type: string, value: string) { data.set(type, value); this.types.push(type) },
    getData: (type: string) => data.get(type) ?? '' }
  const event = new Event('dragstart', { bubbles: true })
  Object.defineProperty(event, 'dataTransfer', { value: dataTransfer })
  await act(async () => row('b').dispatchEvent(event))
  expect(getDragPayload(dataTransfer as unknown as DataTransfer)).toMatchObject({ kind: 'link', target: {
    rel: { location: { kind: 'absolute', location: { steps: levelPath, path: ['output'] } } }, params: { selection: 'full', seed: 'b' },
  } })
  await act(async () => row('a').querySelector<HTMLButtonElement>(`button[title="${cid}"]`)!.click())
  expect(shown()).toMatchObject({ problem: null, params: { ...slice, selection: 'full', seed: 'a' },
    address: { location: { steps: levelPath, path: ['output', 'transcript'] } }, target: { kind: 'value', path: ['transcript'] } })
  // A real node named return still opens that node, independent of the return table.
  const real = level.steps.find(step => step.id === 'real-source')!
  await act(async () => panes.follow(nodeTarget(levelPath, real, { selection: 'full', seed: 'a' }), TRACE))
  expect(shown()).toMatchObject({ problem: null,
    address: { location: { steps: [...levelPath, 'return'], path: [] } }, target: { kind: 'node', step: { id: 'real-source' } } })
  expect(showLinkProblem).not.toHaveBeenCalled()
})
