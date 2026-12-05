// The address and URL cases fxtr's Python port (debug_web/viewer_links.py) checks too, so the MCP
// tools' links spell what the viewer spells.
import { expect, it } from 'vitest'
import cases from './fixtures/viewer-links.json'
import { formatAddress, parseAddress, type Address, type Location, type Params } from '../src/panes/address'
import { EMPTY_URL_STATE, formatUrlState, parseUrlState } from '../src/lib/urlState'

interface FixturePanel {
  view?: string
  steps?: string[]
  cid?: string
  fieldPath?: string[]
  params?: Params
  hasLocation?: boolean
}

function addressOf(panel: FixturePanel): Address {
  const path = panel.fieldPath ?? []
  const location: Location | null = panel.hasLocation === false ? null
    : panel.cid !== undefined ? { root: 'entity', cid: panel.cid, path }
      : { root: 'step', steps: panel.steps ?? [], path }
  return { view: panel.view ?? null, location }
}

interface FixtureCase {
  name: string
  panel?: FixturePanel
  address?: string
  workflow?: FixturePanel
  workflowAddress?: string
  fragment: string
}

it.each(cases as FixtureCase[])('spells the shared address case: $name', (fixture) => {
  const panels = []
  if (fixture.panel !== undefined) {
    const address = addressOf(fixture.panel)
    const params = fixture.panel.params ?? {}
    expect(formatAddress(address, params, { compact: true })).toBe(fixture.address)
    expect(parseAddress(fixture.address!)).toEqual({ address, params })
    panels.push({ stored: { rel: { view: address.view, location: { kind: 'absolute' as const, location: address.location } }, own: params }, pinned: false, collapsed: false })
  }
  let workflow = null
  if (fixture.workflow !== undefined) {
    workflow = { address: addressOf(fixture.workflow), keys: fixture.workflow.params ?? {} }
    expect(formatAddress(workflow.address, workflow.keys, { compact: true })).toBe(fixture.workflowAddress)
  }
  const state = { ...EMPTY_URL_STATE, job: 'J', workflow, panels }
  expect(formatUrlState(state)).toBe(`#${fixture.fragment}`)
  const parsed = parseUrlState(fixture.fragment)
  expect(parsed.problems).toEqual([])
  expect(parsed.state.workflow).toEqual(workflow)
})
