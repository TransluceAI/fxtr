// @vitest-environment jsdom
import {act, useRef, useState, type ReactNode} from 'react'
import {createRoot, type Root} from 'react-dom/client'
import {afterEach, beforeEach, expect, it, vi} from 'vitest'
import * as Popover from '@radix-ui/react-popover'
import {HoverPreview} from '../src/components/HoverPreview'
import {useDismiss} from '../src/lib/dismiss'
import {DOUBLE_ESCAPE_MS, usePanelKeys} from '../src/panes/panelKeys'

let host: HTMLDivElement
let root: Root
let calls: string[]
const reopenable = {
  closeLast: () => calls.push('closeLast'),
  closeAll: () => calls.push('closeAll'),
  reopen: () => calls.push('reopen'),
}

function Keys({children}: {children?: ReactNode}) {
  usePanelKeys(reopenable)
  return <><input aria-label="search" />{children}</>
}

beforeEach(async () => {
  vi.useFakeTimers()
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  calls = []
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  await act(async () => root.render(<Keys />))
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

function press(key: string, options: KeyboardEventInit = {}, target: EventTarget = document.body) {
  target.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles: true, cancelable: true, ...options}))
}

it('closes the last panel on [, reopens on ], and closes every panel on a double Escape', () => {
  press('[')
  press(']')
  press('Escape')
  vi.advanceTimersByTime(DOUBLE_ESCAPE_MS - 100)
  press('Escape')
  expect(calls).toEqual(['closeLast', 'reopen', 'closeAll'])
  // A third Escape starts again.
  press('Escape')
  expect(calls).toHaveLength(3)
})

it('takes two Escapes far apart, or with another key between them, as no double Escape', () => {
  press('Escape')
  vi.advanceTimersByTime(DOUBLE_ESCAPE_MS + 100)
  press('Escape')
  press('[')
  press('Escape')
  expect(calls).toEqual(['closeLast'])
})

it('does nothing while typing', () => {
  const input = host.querySelector('input')!
  press('[', {}, input)
  press('Escape', {}, input)
  press('Escape', {}, input)
  expect(calls).toEqual([])
})

it.each(['metaKey', 'ctrlKey', 'altKey', 'shiftKey', 'repeat', 'isComposing'] as const)(
  'ignores keys with %s and breaks the Escape sequence', (modifier) => {
    press('Escape')
    for (const key of ['[', ']', 'Escape', 'Escape']) press(key, {[modifier]: true})
    press('Escape')
    expect(calls).toEqual([])
    press('Escape')
    expect(calls).toEqual(['closeAll'])
  },
)

it.each(['preventDefault', 'stopPropagation'] as const)('lets a renderer consume keys with %s', (consume) => {
  const renderer = document.createElement('div')
  renderer.tabIndex = 0
  renderer.addEventListener('keydown', event => event[consume]())
  host.append(renderer)
  press('Escape')
  for (const key of ['[', ']', 'Escape']) press(key, {}, renderer)
  press('Escape')
  expect(calls).toEqual([])
})

it('breaks the Escape sequence for an unrelated key', () => {
  press('Escape')
  press('j')
  press('Escape')
  expect(calls).toEqual([])
})

it('does not treat an inline listbox as an open popup', () => {
  const list = document.createElement('div')
  list.setAttribute('role', 'listbox')
  host.append(list)
  press('[')
  expect(calls).toEqual(['closeLast'])
})

function Popup({kind}: {kind: 'local' | 'radix' | 'hover'}) {
  const [open, setOpen] = useState(true)
  const ref = useRef<HTMLDivElement>(null)
  useDismiss(ref, kind === 'local' && open, () => setOpen(false))
  const content = <div data-testid="popup">Details</div>
  if (kind === 'local') return open ? <div ref={ref}>{content}</div> : null
  if (kind === 'hover') return (
    <HoverPreview open={open} onOpenChange={setOpen} side="bottom" align="start" trigger={<button>Details</button>}>
      {content}
    </HoverPreview>
  )
  return (
    <Popover.Root open={open} onOpenChange={setOpen}>
      <Popover.Trigger>Details</Popover.Trigger>
      <Popover.Portal>
        <Popover.Content onOpenAutoFocus={event => event.preventDefault()} onCloseAutoFocus={event => event.preventDefault()}>
          {content}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  )
}

it.each(['local', 'radix', 'hover'] as const)("does not count Escape used to dismiss a %s popup", async (kind) => {
  press('Escape')
  await act(async () => root.render(<Keys><Popup kind={kind} /></Keys>))
  expect(document.querySelector('[data-testid="popup"]')).not.toBeNull()
  await act(async () => press('Escape'))
  expect(document.querySelector('[data-testid="popup"]')).toBeNull()
  press('Escape')
  expect(calls).toEqual([])
  press('Escape')
  expect(calls).toEqual(['closeAll'])
})
