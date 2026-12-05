// @vitest-environment jsdom
import {act} from 'react'
import {createRoot} from 'react-dom/client'
import {afterEach, beforeEach, expect, it, vi} from 'vitest'
import {ViewShellProvider, type InvocationRecord, type ViewShell} from 'fxtr-view'
import {OpenLevelContext} from '../src/lib/openLevel'
import {DefaultInvocationPanel} from '../src/views/DefaultInvocationPanel'
import {inProgress, overviewOf} from './fixtures'

let host: HTMLDivElement
let root: ReturnType<typeof createRoot>
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  host = document.createElement('div')
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  vi.unstubAllGlobals()
})

/** A workflow invocation at `root/inner` whose runs are `roll` (one of two invocations done, one
 *  running) and `grade` (no invocations yet), as its level's overview says. */
async function render(opener: {open: (pathname: string, card?: string) => void; shown: string} | null) {
  const pathname = 'root/inner'
  const level = inProgress({pathname, workflowName: 'inner'})
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
    const {query} = JSON.parse(String(init!.body))
    if (query.includes('levelOverview')) return {ok: true, json: async () => ({data: {levelOverview: overviewOf(level)}})}
    throw new Error(`unexpected query: ${query}`)
  }))
  const record: InvocationRecord = {
    ref: {jobId: 'job-runs', kind: 'workflow', pathname}, name: 'inner', state: 'running', error: null, inputs: {}, output: null,
    children: [
      {nodeName: 'roll', name: 'roll', kind: 'step', dims: ['seed'], spawns: []},
      {nodeName: 'grade', name: 'grade', kind: 'step', dims: [], spawns: []},
    ],
  }
  const shell: ViewShell = {
    useEntity: () => ({status: 'loading', promise: new Promise(() => {})}) as never,
    useInvocation: () => ({status: 'loaded', value: record}),
    EntityLinkImpl: () => null,
  }
  await act(async () => root.render(
    <ViewShellProvider shell={shell}>
      <OpenLevelContext.Provider value={opener}>
        <DefaultInvocationPanel spawn={{key: {}, ref: record.ref, output: null}} />
      </OpenLevelContext.Provider>
    </ViewShellProvider>))
  await act(async () => {})  // the level's overview arrives
}

const runRows = () => [...host.querySelectorAll('section')].find((section) => section.querySelector('h3')?.textContent === 'Runs')!
  .querySelectorAll('li')

it("draws a workflow invocation's runs as their cards do, each going to its card", async () => {
  const opened: [string, string | undefined][] = []
  await render({open: (pathname, card) => opened.push([pathname, card]), shown: 'root'})
  const rows = [...runRows()]
  expect(rows.map((row) => [row.querySelector('[class*="runName"]')!.textContent, row.querySelector('[class*="runStatus"]')!.textContent]))
    .toEqual([['roll', '50% · 1 running'], ['grade', 'waiting']])
  expect(host.textContent).not.toContain('spawns')
  // A run with work left over several invocations has its progress line; one with none has not.
  expect(rows.map((row) => row.querySelector('[class*="line"]') !== null)).toEqual([true, false])
  await act(async () => rows[0]!.querySelector('button')!.click())
  expect(opened).toEqual([['root/inner', 'roll']])
})

it('names the runs without a way to their cards outside a job view', async () => {
  await render(null)
  expect([...runRows()].map((row) => row.querySelector('button'))).toEqual([null, null])
})
