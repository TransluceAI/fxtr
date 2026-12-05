// @vitest-environment jsdom
import {act} from 'react'
import {createRoot, type Root} from 'react-dom/client'
import {afterEach, beforeEach, expect, it, vi} from 'vitest'
import {ViewerSettings} from '../src/components/ViewerSettings'
import {configureViewer, LOCAL_CONFIG, type ViewerConfig} from '../src/config'
import {autoAdvanceOn, setAutoAdvance} from '../src/lib/autoAdvance'
import {setTheme} from '../src/lib/theme'

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  configureViewer(LOCAL_CONFIG)
  setTheme('system')
  setAutoAdvance(true)
  vi.unstubAllGlobals()
})

async function renderFoot(config: ViewerConfig) {
  configureViewer(config)
  await act(async () => root.render(<ViewerSettings />))
}

const button = (name: string) => host.querySelector<HTMLButtonElement>(`button[aria-label="${name}"]`)

const autoAdvance = (label: 'on' | 'off') =>
  [...host.querySelectorAll('[role="group"][aria-label="Auto-advance"] button')].find((b) => b.textContent === label) as HTMLButtonElement

it('gives a local viewer the auto-advance and theme rows, whose choices apply at once', async () => {
  await renderFoot(LOCAL_CONFIG)
  expect(host.querySelector('[role="note"]')).toBeNull()
  expect([...host.querySelectorAll('[role="group"][aria-label="Theme"] button')].map((b) => b.getAttribute('aria-label')))
    .toEqual(['Follow the system theme', 'Light theme', 'Dark theme'])
  expect(button('Follow the system theme')!.getAttribute('aria-pressed')).toBe('true')

  await act(async () => button('Dark theme')!.click())
  expect(document.documentElement.dataset.theme).toBe('dark')
  expect(button('Dark theme')!.getAttribute('aria-pressed')).toBe('true')
  expect(button('Follow the system theme')!.getAttribute('aria-pressed')).toBe('false')
})

it('keeps a pick in localStorage, or gives it to the page that frames the viewer', async () => {
  const kept = new Map<string, string>()
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => kept.get(key) ?? null,
    setItem: (key: string, value: string) => kept.set(key, value),
    removeItem: (key: string) => kept.delete(key),
  })
  await renderFoot(LOCAL_CONFIG)
  await act(async () => button('Light theme')!.click())
  expect(kept.get('fxtr-theme')).toBe('light')
  await act(async () => button('Follow the system theme')!.click())
  expect(kept.has('fxtr-theme')).toBe(false)

  const keepTheme = vi.fn()
  await renderFoot({...LOCAL_CONFIG, keepTheme})
  await act(async () => button('Dark theme')!.click())
  expect(document.documentElement.dataset.theme).toBe('dark')
  expect(keepTheme).toHaveBeenCalledWith('dark')
  expect(kept.has('fxtr-theme')).toBe(false)
})

it('shows a configured notice, its detail on hover, and a details action above the theme row', async () => {
  const run = vi.fn()
  await renderFoot({
    ...LOCAL_CONFIG,
    notice: {text: 'renderers: default', detail: 'Shown with the default renderers.'},
    detailsAction: {label: 'job details and sharing', run},
  })
  const note = host.querySelector('[role="note"]')!
  expect(note.textContent).toBe('renderers: default')
  expect(note.getAttribute('title')).toBe('Shown with the default renderers.')
  const details = [...host.querySelectorAll('button')].find((b) => b.textContent === 'job details and sharing')!
  const theme = host.querySelector('[role="group"][aria-label="Theme"]')!
  expect(note.compareDocumentPosition(details) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(details.compareDocumentPosition(theme) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

  await act(async () => details.click())
  expect(run).toHaveBeenCalledTimes(1)
})

it('keeps auto-advance on until it is turned off, for every tab of the browser', async () => {
  await renderFoot(LOCAL_CONFIG)
  expect(autoAdvance('on').getAttribute('aria-pressed')).toBe('true')
  expect(autoAdvanceOn()).toBe(true)

  await act(async () => autoAdvance('off').click())
  expect(autoAdvanceOn()).toBe(false)
  expect(localStorage.getItem('fxtr-auto-advance')).toBe('off')
  expect(autoAdvance('off').getAttribute('aria-pressed')).toBe('true')

  // Another tab turns it on again: this tab's row follows.
  localStorage.removeItem('fxtr-auto-advance')
  await act(async () => window.dispatchEvent(new StorageEvent('storage', {key: 'fxtr-auto-advance'})))
  expect(autoAdvance('on').getAttribute('aria-pressed')).toBe('true')
})

it('has no auto-advance row in a viewer that hears no launches', async () => {
  await renderFoot({...LOCAL_CONFIG, eventsUrl: null})
  expect(host.querySelector('[role="group"][aria-label="Auto-advance"]')).toBeNull()
  expect(host.querySelector('[role="group"][aria-label="Theme"]')).not.toBeNull()
})
